"""Orchestrator: turns a user's prompt into tasks and tracks the build.

Build flow for "create an inventory tracking system":

  1. POST /apps            -> app record created (status "building"),
                              one "tables" task put on the queue.
  2. worker finishes it    -> POST /internal/tasks/{id}/done
                              -> one "screens" task per table is queued.
  3. last screens task done -> app status "review"; the user looks at the
                              tables and approves them.
  4. POST /apps/{id}/approve -> the query executor creates the tables in
                              PostgreSQL; app status "live".

A later change ("add a reorder level to products") is a single "modify"
task. If the change leaves the tables alone the app goes straight back to
"live"; otherwise the user approves the new tables first.

Tasks travel on a Redis Stream ("tasks") read by the "workers" consumer
group, so a task stays in the stream until a worker acknowledges it.
Per-task status lives in a Redis hash so the UI can show progress.
"""

import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx
import redis
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from common import spec_client
from common.security import current_user, internal_headers, require_internal
from common.spec import SpecError, validate_spec

log = logging.getLogger("orchestrator")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
SPEC_STORE_URL = spec_client.SPEC_STORE_URL  # the client finds the current main
QUERY_EXECUTOR_URL = os.environ.get("QUERY_EXECUTOR_URL", "http://query-executor:8000")
STREAM = "tasks"
GROUP = "workers"

app = FastAPI(title="orchestrator")
r = redis.Redis.from_url(REDIS_URL, decode_responses=True)
http = httpx.Client(timeout=30, headers=internal_headers())
spec_http = spec_client.client(timeout=30, headers=internal_headers())


# ---------------------------------------------------------------- helpers

def call(method: str, url: str, client: httpx.Client = http, **kwargs) -> Any:
    """Call another service; pass its error status through to our caller."""
    try:
        resp = client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "service unavailable: %s" % exc)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        raise HTTPException(resp.status_code, detail)
    return resp.json()


def spec_store(method: str, path: str, **kwargs) -> Any:
    return call(method, SPEC_STORE_URL + path, client=spec_http, **kwargs)


def owned_app(app_id: str, user: Dict[str, Any]) -> Dict[str, Any]:
    meta = spec_store("GET", "/apps/%s" % app_id)
    if meta["owner_id"] != user["id"]:
        raise HTTPException(404, "no such app")  # do not reveal that it exists
    return meta


def latest_spec(app_id: str) -> Optional[Dict[str, Any]]:
    try:
        return spec_store("GET", "/apps/%s/versions/latest" % app_id)["spec"]
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise


def enqueue(app_id: str, kind: str, payload: Dict[str, Any]) -> str:
    task_id = uuid.uuid4().hex[:12]
    task = {
        "id": task_id, "app_id": app_id, "kind": kind, "status": "queued",
        "payload": json.dumps(payload), "error": "", "attempts": "0",
        "created_at": str(time.time()), "label": task_label(kind, payload),
    }
    pipe = r.pipeline()
    pipe.hset("task:%s" % task_id, mapping=task)
    pipe.rpush("app:%s:tasks" % app_id, task_id)
    pipe.xadd(STREAM, {"task_id": task_id})
    pipe.execute()
    log.info("app %s: queued %s task %s", app_id, kind, task_id)
    return task_id


def task_label(kind: str, payload: Dict[str, Any]) -> str:
    if kind == "tables":
        return "Design the tables"
    if kind == "screens":
        return "Design screens for %s" % payload["table"]
    return "Apply change: %s" % payload.get("prompt", "")[:60]


def app_tasks(app_id: str) -> List[Dict[str, Any]]:
    ids = r.lrange("app:%s:tasks" % app_id, 0, -1)
    pipe = r.pipeline()
    for tid in ids:
        pipe.hgetall("task:%s" % tid)
    out = []
    for t in pipe.execute():
        if t:
            t.pop("payload", None)
            out.append(t)
    return out


def finish_build(app_id: str) -> None:
    """All tasks for this build are done: decide between "review" and "live"."""
    meta = spec_store("GET", "/apps/%s" % app_id)
    if meta["status"] != "building":
        return  # an earlier task already failed this build
    latest = meta["latest_version"]
    approved = meta["approved_version"]
    if approved:
        old = spec_store("GET", "/apps/%s/versions/%d" % (app_id, approved))["spec"]
        new = spec_store("GET", "/apps/%s/versions/%d" % (app_id, latest))["spec"]
        if old["tables"] == new["tables"]:
            # Only screens changed; the database already matches.
            spec_store("PATCH", "/apps/%s" % app_id,
                       json={"status": "live", "approved_version": latest, "error": None})
            return
    spec_store("PATCH", "/apps/%s" % app_id, json={"status": "review", "error": None})


@app.on_event("startup")
def startup() -> None:
    for _ in range(30):
        try:
            r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
            break
        except redis.ResponseError as exc:
            if "BUSYGROUP" in str(exc):
                break
            raise
        except redis.ConnectionError:
            log.info("waiting for Redis")
            time.sleep(2)


@app.get("/health")
def health():
    return {"ok": True}


# ---------------------------------------------------------- user endpoints

class Prompt(BaseModel):
    prompt: str


def clean_prompt(text: str) -> str:
    text = " ".join(text.split())
    if not 5 <= len(text) <= 2000:
        raise HTTPException(400, "prompt must be 5-2000 characters")
    return text


@app.post("/apps", status_code=201)
def create_app(body: Prompt, user=Depends(current_user)):
    prompt = clean_prompt(body.prompt)
    meta = spec_store("POST", "/apps", json={
        "owner_id": user["id"], "name": prompt[:60], "prompt": prompt, "status": "building",
    })
    enqueue(meta["id"], "tables", {"prompt": prompt})
    return meta


class ImportBody(BaseModel):
    spec: Dict[str, Any]


@app.post("/apps/import", status_code=201)
def import_app(body: ImportBody, user=Depends(current_user)):
    """Load a hand-written spec (no LLM involved). It still needs approval."""
    try:
        validate_spec(body.spec, require_screens=True)
    except SpecError as exc:
        raise HTTPException(422, {"errors": exc.errors})
    meta = spec_store("POST", "/apps", json={
        "owner_id": user["id"], "name": body.spec["name"], "prompt": "(imported)", "status": "review",
    })
    spec_store("POST", "/apps/%s/versions" % meta["id"], json={
        "spec": body.spec, "base_version": 0, "author": "user:%s" % user["username"],
        "message": "imported hand-written spec",
    })
    return spec_store("GET", "/apps/%s" % meta["id"])


@app.get("/apps")
def list_apps(user=Depends(current_user)):
    return spec_store("GET", "/apps", params={"owner_id": user["id"]})


@app.get("/apps/{app_id}")
def get_app(app_id: str, user=Depends(current_user)):
    meta = owned_app(app_id, user)
    return {"app": meta, "spec": latest_spec(app_id), "tasks": app_tasks(app_id)}


@app.get("/apps/{app_id}/versions")
def list_versions(app_id: str, user=Depends(current_user)):
    owned_app(app_id, user)
    return spec_store("GET", "/apps/%s/versions" % app_id)


@app.get("/apps/{app_id}/versions/{version}")
def get_version(app_id: str, version: int, user=Depends(current_user)):
    owned_app(app_id, user)
    return spec_store("GET", "/apps/%s/versions/%d" % (app_id, version))


@app.post("/apps/{app_id}/approve")
def approve(app_id: str, user=Depends(current_user)):
    meta = owned_app(app_id, user)
    if meta["status"] != "review":
        raise HTTPException(409, "app is %s, not waiting for review" % meta["status"])
    version = spec_store("GET", "/apps/%s/versions/latest" % app_id)
    try:
        validate_spec(version["spec"], require_screens=True)
    except SpecError as exc:
        raise HTTPException(422, {"errors": exc.errors})
    call("POST", QUERY_EXECUTOR_URL + "/internal/provision",
         json={"app_id": app_id, "spec": version["spec"]})
    log.info("app %s: version %d approved and provisioned", app_id, version["version"])
    return spec_store("PATCH", "/apps/%s" % app_id,
                      json={"status": "live", "approved_version": version["version"], "error": None})


@app.post("/apps/{app_id}/changes", status_code=202)
def request_change(app_id: str, body: Prompt, user=Depends(current_user)):
    meta = owned_app(app_id, user)
    if meta["status"] == "building":
        raise HTTPException(409, "app is still building")
    if meta["latest_version"] == 0:
        raise HTTPException(409, "app has no spec to change yet")
    prompt = clean_prompt(body.prompt)
    spec_store("PATCH", "/apps/%s" % app_id, json={"status": "building", "error": None})
    task_id = enqueue(app_id, "modify", {"prompt": prompt})
    return {"task_id": task_id}


# ------------------------------------------------------ worker callbacks

class TaskResult(BaseModel):
    ok: bool
    error: str = ""


@app.post("/internal/tasks/{task_id}/done", dependencies=[Depends(require_internal)])
def task_done(task_id: str, body: TaskResult):
    task = r.hgetall("task:%s" % task_id)
    if not task:
        raise HTTPException(404, "no such task")
    # A task can be reported twice if a worker dies after reporting but
    # before acknowledging the stream entry. Only the first report counts.
    if not r.set("task:%s:reported" % task_id, "1", nx=True):
        return {"duplicate": True}

    app_id, kind = task["app_id"], task["kind"]
    r.hset("task:%s" % task_id, mapping={"status": "done" if body.ok else "failed", "error": body.error})

    if not body.ok:
        log.warning("app %s: %s task %s failed: %s", app_id, kind, task_id, body.error)
        spec_store("PATCH", "/apps/%s" % app_id,
                   json={"status": "failed", "error": "%s: %s" % (task["label"], body.error)})
        return {"ok": True}

    if kind == "tables":
        spec = latest_spec(app_id)
        tables = [t["name"] for t in spec["tables"]]
        r.set("app:%s:pending" % app_id, len(tables))
        for name in tables:
            enqueue(app_id, "screens", {"table": name})
    elif kind == "screens":
        if r.decr("app:%s:pending" % app_id) == 0:
            finish_build(app_id)
    elif kind == "modify":
        finish_build(app_id)
    return {"ok": True}
