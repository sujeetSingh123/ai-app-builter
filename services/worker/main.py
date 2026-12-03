"""Agent worker: takes tasks off the queue and fills in part of an app spec.

Loop:
  1. Read one task from the Redis Stream as a member of the "workers"
     consumer group. Redis remembers the task is ours until we XACK it.
  2. Lock the part of the app the task edits (a leased lock with a fencing
     token, see common/locks.py).
  3. Ask Claude (or the replay fixtures) for that part of the spec.
  4. Validate the answer and save a new version in the spec store. The
     save names the version we started from; if another writer got in
     first (409) we re-read the latest spec and apply our part again. The
     save also carries the task id (so it happens at most once per task)
     and the lock's fencing token.
  5. Tell the orchestrator the task is done, then XACK it.

Check-ins and takeover. While a task runs, a background thread checks in
every HEARTBEAT_SECONDS: it re-claims the task's stream entry for this
worker, which resets the entry's idle time in Redis's pending list, and it
renews the lock lease. Redis's pending list is therefore what tracks
check-ins; no separate monitor is needed. Every idle worker runs XAUTOCLAIM
for entries idle longer than CLAIM_IDLE_SECONDS, which takes over the tasks
of any worker that stopped checking in (crashed pod, dead node). A task
that has been started MAX_DELIVERIES times is failed, so one bad task cannot
crash workers forever.

If the original worker was only slow, not dead, it notices that the entry
now belongs to someone else and stops without saving, reporting or
acknowledging. If it saves anyway before noticing, the task-id check and
the fencing token in the spec store keep it from adding a second version.
"""

import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
import redis

from common import spec_client
from common.locks import Lease, LockBusy, acquire
from common.security import internal_headers
from common.spec import SpecError, find_table, screen_errors, sort_screens, spec_errors, validate_spec
from llm import LLM, LLMError, PermanentLLMError, extract_json
from prompts import modify_prompt, screens_prompt, tables_prompt

log = logging.getLogger("worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
SPEC_STORE_URL = spec_client.SPEC_STORE_URL  # the client finds the current main
ORCHESTRATOR_URL = os.environ.get("ORCHESTRATOR_URL", "http://orchestrator:8000")
LLM_ATTEMPTS = int(os.environ.get("LLM_ATTEMPTS", "3"))
SAVE_ATTEMPTS = 5
STREAM, GROUP = "tasks", "workers"
CONSUMER = os.environ.get("WORKER_NAME", socket.gethostname())


def _readable_name() -> str:
    """A name people can follow in logs and the UI: worker-0 in Kubernetes
    (the pod name), worker-1 in Docker Compose (from the container name,
    which Docker's DNS returns for the container's own address). The Redis
    consumer name stays CONSUMER; this is only for display."""
    m = re.search(r"worker-\d+", CONSUMER)
    if m:
        return m.group(0)
    try:
        ip = socket.gethostbyname(socket.gethostname())
        m = re.search(r"worker-\d+", socket.gethostbyaddr(ip)[0])
        if m:
            return m.group(0)
    except OSError:
        pass
    return CONSUMER


WORKER_LABEL = _readable_name()
NAMES_KEY = "worker:names"  # consumer name -> readable name, for every worker that ever ran


def name_of(r: redis.Redis, consumer: str) -> str:
    """Readable name of another worker, falling back to its consumer name."""
    if not consumer:
        return "?"
    try:
        return r.hget(NAMES_KEY, consumer) or consumer
    except redis.RedisError:
        return consumer

HEARTBEAT_SECONDS = float(os.environ.get("HEARTBEAT_SECONDS", "5"))
CLAIM_IDLE_SECONDS = float(os.environ.get("CLAIM_IDLE_SECONDS", "30"))
LOCK_LEASE_SECONDS = float(os.environ.get("LOCK_LEASE_SECONDS", "30"))
TASK_MAX_SECONDS = float(os.environ.get("TASK_MAX_SECONDS", "600"))
MAX_DELIVERIES = int(os.environ.get("MAX_DELIVERIES", "3"))
# Consumers with nothing pending that have not touched Redis for this long
# are removed from the group (left over by removed containers or scale-downs).
STALE_CONSUMER_SECONDS = float(os.environ.get("STALE_CONSUMER_SECONDS", "600"))

# Re-claim our own pending entry to reset its idle time, but only if it is
# still ours: a plain XCLAIM would steal it back from a worker that has
# already taken over. KEYS[1] stream; ARGV: group, consumer, entry id.
_CHECK_IN = """
local p = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)
if #p == 0 or p[1][2] ~= ARGV[2] then return 0 end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""


class TaskFailed(Exception):
    pass


class TaskLost(Exception):
    """Another worker has taken this task over; stop without side effects."""


class CheckIn:
    """Background thread that checks in for one running task."""

    def __init__(self, r: redis.Redis, entry_id: str, task_key: str) -> None:
        self.r, self.entry_id, self.task_key = r, entry_id, task_key
        self.lease: Optional[Lease] = None
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> "CheckIn":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join()

    def check(self) -> None:
        if self.lost.is_set():
            raise TaskLost()

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            if time.monotonic() - self._started > TASK_MAX_SECONDS:
                # Stuck (e.g. a hung call): stop checking in, so the entry goes
                # idle and another worker takes the task over.
                log.warning("task %s ran past %ds; no longer checking in", self.task_key, TASK_MAX_SECONDS)
                return
            try:
                still_ours = self.r.eval(_CHECK_IN, 1, STREAM, GROUP, CONSUMER, self.entry_id)
                if still_ours and self.lease is not None:
                    still_ours = self.lease.renew()
                if not still_ours:
                    log.warning("%s was taken over by another worker (now %s); %s stops",
                                self.task_key, name_of(self.r, self.r.hget(self.task_key, "worker")),
                                WORKER_LABEL)
                    self.lost.set()
                    return
                self.r.hset(self.task_key, "heartbeat_at", str(time.time()))
            except redis.RedisError as exc:
                log.warning("check-in failed (%s); will retry", exc)


class Worker:
    def __init__(self) -> None:
        self.r = redis.Redis.from_url(REDIS_URL, decode_responses=True)
        self.http = httpx.Client(timeout=30, headers=internal_headers())
        self.specs = spec_client.client(timeout=30, headers=internal_headers())
        self.llm = LLM()
        self.task_id = ""
        self.checkin: Optional[CheckIn] = None

    # ------------------------------------------------------------ plumbing

    def ensure_group(self) -> None:
        while True:
            try:
                self.r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
                return
            except redis.ResponseError as exc:
                if "BUSYGROUP" in str(exc):
                    return
                raise
            except redis.ConnectionError:
                log.info("waiting for Redis")
                time.sleep(2)

    def latest(self, app_id: str) -> Tuple[int, Optional[Dict[str, Any]]]:
        resp = self.specs.get(f"{SPEC_STORE_URL}/apps/{app_id}/versions/latest")
        if resp.status_code == 404:
            return 0, None
        resp.raise_for_status()
        body = resp.json()
        return body["version"], body["spec"]

    def save(self, app_id: str, kind: str, label: str,
             build: Callable[[Optional[Dict[str, Any]]], Dict[str, Any]]) -> int:
        """Apply `build` to the latest spec and save it, retrying on conflicts."""
        ci = self.checkin
        for _ in range(SAVE_ATTEMPTS):
            base_version, base = self.latest(app_id)
            spec = build(base)
            ci.check()  # do not save work for a task someone else now owns
            resp = self.specs.post(f"{SPEC_STORE_URL}/apps/{app_id}/versions", json={
                "spec": spec, "base_version": base_version,
                "author": f"agent:{WORKER_LABEL}", "message": label,
                "task_id": self.task_id, "lock_key": ci.lease.key, "fence": ci.lease.fence,
            })
            if resp.status_code == 200 and resp.json().get("duplicate"):
                log.info("app %s: task %s was already saved as version %d",
                         app_id, self.task_id, resp.json()["version"])
                return resp.json()["version"]
            if resp.status_code == 412:
                raise TaskLost()  # our lease passed to another holder, who saved first
            if resp.status_code == 409:
                log.info("app %s: version conflict, re-reading and retrying", app_id)
                continue
            if resp.status_code == 422:
                raise TaskFailed(f"spec store rejected the spec: {resp.json().get('detail')}")
            resp.raise_for_status()
            return resp.json()["version"]
        raise TaskFailed(f"gave up after {SAVE_ATTEMPTS} version conflicts")

    def ask(self, prompt: Tuple[str, str], tag: str, check: Callable[[Dict[str, Any]], Dict[str, Any]]):
        """Call the LLM and validate the answer, retrying with backoff."""
        system, user = prompt
        last_error = ""
        for attempt in range(1, LLM_ATTEMPTS + 1):
            try:
                return check(extract_json(self.llm.complete(system, user, tag=tag)))
            except PermanentLLMError as exc:
                raise TaskFailed(str(exc))
            except (LLMError, SpecError) as exc:
                last_error = str(exc)
                log.warning("%s attempt %d/%d failed: %s", tag, attempt, LLM_ATTEMPTS, last_error)
                if attempt < LLM_ATTEMPTS:
                    time.sleep(2 ** attempt)
        raise TaskFailed(f"no usable answer after {LLM_ATTEMPTS} attempts: {last_error}")

    # ------------------------------------------------------------ handlers
    # Each do_* method below builds one (system, user) prompt, asks the LLM
    # for it, validates the answer with a small `check` function, and saves
    # the result. `check` is nested so it can see the table/payload it is
    # validating against without needing its own parameter list.

    def do_tables(self, app_id: str, payload: Dict[str, Any], label: str) -> int:
        def check(answer: Dict[str, Any]) -> Dict[str, Any]:
            """Turn the LLM's answer into a spec with no screens yet, and validate it."""
            spec = {"name": answer.get("name"), "description": answer.get("description", ""),
                    "tables": answer.get("tables"), "screens": []}
            validate_spec(spec)
            return spec

        spec = self.ask(tables_prompt(payload["prompt"]), "tables", check)
        return self.save(app_id, "tables", label, lambda base: spec)

    def do_screens(self, app_id: str, payload: Dict[str, Any], label: str) -> int:
        table = payload["table"]
        _, base = self.latest(app_id)
        if base is None or find_table(base, table) is None:
            raise TaskFailed(f"table {table!r} is not in the spec")

        def check(answer: Dict[str, Any]) -> Dict[str, Any]:
            """Make sure the answer has exactly one list, one detail and one form
            screen for `table`, and that they only reference real fields."""
            screens = answer.get("screens")
            if not isinstance(screens, list):
                raise SpecError(["reply needs a 'screens' list"])
            by_type = {}
            for s in screens:
                if isinstance(s, dict) and s.get("type") in ("list", "detail", "form"):
                    s["table"] = table
                    s["id"] = f"{table}_{s['type']}"
                    by_type[s["type"]] = s
            if set(by_type) != {"list", "detail", "form"}:
                raise SpecError(["reply needs one list, one detail and one form screen"])
            screens = [by_type["list"], by_type["detail"], by_type["form"]]
            errors = screen_errors(screens, base["tables"])
            if errors:
                raise SpecError(errors)
            return {"screens": screens}

        new_screens = self.ask(screens_prompt(base, table), f"screens:{table}", check)["screens"]

        def merge(latest: Optional[Dict[str, Any]]) -> Dict[str, Any]:
            """Drop this table's old screens (if any) from whatever is now the
            latest spec, and add the freshly generated ones in their place."""
            spec = json.loads(json.dumps(latest))
            spec["screens"] = [s for s in spec.get("screens", []) if s.get("table") != table] + new_screens
            sort_screens(spec)
            return spec

        return self.save(app_id, "screens", label, merge)

    def do_modify(self, app_id: str, payload: Dict[str, Any], label: str) -> int:
        def build(base: Optional[Dict[str, Any]]) -> Dict[str, Any]:
            """Ask the LLM to rewrite the whole spec per the user's change request."""
            if base is None:
                raise TaskFailed("app has no spec to modify")

            def check(answer: Dict[str, Any]) -> Dict[str, Any]:
                errors = spec_errors(answer, require_screens=True)
                if errors:
                    raise SpecError(errors)
                sort_screens(answer)
                return answer

            return self.ask(modify_prompt(base, payload["prompt"]), "modify", check)

        return self.save(app_id, "modify", label, build)

    # ------------------------------------------------------------ main loop

    def report(self, task_id: str, ok: bool, error: str = "") -> None:
        for attempt in range(10):
            try:
                resp = self.http.post(f"{ORCHESTRATOR_URL}/internal/tasks/{task_id}/done",
                                      json={"ok": ok, "error": error})
                resp.raise_for_status()
                return
            except httpx.HTTPError as exc:
                log.warning("could not report task %s (%s); retrying", task_id, exc)
                time.sleep(min(2 ** attempt, 30))
        raise RuntimeError("orchestrator unreachable")

    def handle(self, entry_id: str, fields: Dict[str, str]) -> None:
        task_id = fields["task_id"]
        key = f"task:{task_id}"
        task = self.r.hgetall(key)
        if not task:
            log.warning("stream entry %s points at unknown task %s; dropping", entry_id, task_id)
            self.r.xack(STREAM, GROUP, entry_id)
            return
        if task["status"] in ("done", "failed"):
            self.r.xack(STREAM, GROUP, entry_id)  # finished before a crash, just not acked
            return

        attempts = self.r.hincrby(key, "attempts", 1)
        previous = task.get("worker")
        self.r.hset(key, mapping={"status": "running", "worker": CONSUMER, "worker_name": WORKER_LABEL,
                                  "started_at": str(time.time()), "heartbeat_at": str(time.time())})
        if previous and previous != CONSUMER:
            log.info("task %s: taking over from %s (attempt %d): %s now runs \"%s\"",
                     task_id, name_of(self.r, previous), attempts, WORKER_LABEL, task.get("label", ""))
        if attempts > MAX_DELIVERIES:
            self.report(task_id, False,
                        f"gave up after {MAX_DELIVERIES} attempts; the workers running it kept stopping")
            self.r.xack(STREAM, GROUP, entry_id)
            return

        app_id, kind = task["app_id"], task["kind"]
        payload = json.loads(task["payload"])
        handler = {"tables": self.do_tables, "screens": self.do_screens, "modify": self.do_modify}[kind]
        part = f"screens:{payload['table']}" if kind == "screens" else kind
        log.info("app %s: running %s task %s (\"%s\") on %s", app_id, kind, task_id, task["label"], WORKER_LABEL)
        self.task_id = task_id
        with CheckIn(self.r, entry_id, key) as ci:
            self.checkin = ci
            try:
                try:
                    # Wait a little longer than one lease: if the holder died,
                    # its lease runs out within that time.
                    ci.lease = acquire(self.r, f"lock:app:{app_id}:{part}", CONSUMER,
                                       lease_ms=int(LOCK_LEASE_SECONDS * 1000),
                                       wait_s=LOCK_LEASE_SECONDS + 5)
                except LockBusy as exc:
                    raise TaskFailed(str(exc))
                log.info("app %s: locked %s (fence %d)", app_id, ci.lease.key, ci.lease.fence)
                try:
                    version = handler(app_id, payload, task["label"])
                finally:
                    ci.lease.release()
                ci.check()
                log.info("app %s: %s task %s saved version %d (done by %s)",
                         app_id, kind, task_id, version, WORKER_LABEL)
                ok, error = True, ""
            except TaskLost:
                log.warning("task %s now belongs to another worker (%s); %s leaves it to them",
                            task_id, name_of(self.r, self.r.hget(key, "worker")), WORKER_LABEL)
                return  # no report, no XACK: the new owner does both
            except Exception as exc:  # any failure fails the task; the app shows the reason
                log.exception("task %s failed", task_id)
                ok, error = False, str(exc) or exc.__class__.__name__
        self.report(task_id, ok, error)
        self.r.xack(STREAM, GROUP, entry_id)

    def take_over(self) -> None:
        """Claim tasks whose worker stopped checking in, and run them."""
        try:
            _, entries, _ = self.r.xautoclaim(STREAM, GROUP, CONSUMER,
                                              min_idle_time=int(CLAIM_IDLE_SECONDS * 1000),
                                              start_id="0-0", count=1)
        except redis.RedisError as exc:
            log.warning("XAUTOCLAIM failed: %s", exc)
            return
        for entry_id, fields in entries:
            if not fields:  # entry was trimmed from the stream
                self.r.xack(STREAM, GROUP, entry_id)
                continue
            task_key = f"task:{fields.get('task_id', '')}"
            try:
                gone, what = self.r.hmget(task_key, "worker", "label")
            except redis.RedisError:
                gone, what = None, None
            log.info("%s claimed %s (task %s, \"%s\") from %s, a worker that stopped checking in",
                     WORKER_LABEL, entry_id, fields.get("task_id"), what or "?", name_of(self.r, gone))
            self.handle(entry_id, fields)

    def remove_stale_consumers(self) -> None:
        """Drop group members that have nothing pending and have been gone a long time."""
        try:
            for c in self.r.xinfo_consumers(STREAM, GROUP):
                # "idle" counts from the consumer's last read attempt, and a
                # live worker blocks in XREADGROUP every few seconds.
                if (c["name"] != CONSUMER and c["pending"] == 0
                        and c["idle"] > STALE_CONSUMER_SECONDS * 1000):
                    self.r.xgroup_delconsumer(STREAM, GROUP, c["name"])
                    log.info("removed stale consumer %s", c["name"])
        except redis.RedisError as exc:
            log.warning("consumer cleanup failed: %s", exc)

    def run(self) -> None:
        self.ensure_group()
        self.r.hset(NAMES_KEY, CONSUMER, WORKER_LABEL)
        log.info("worker %s (%s) ready (LLM mode: %s)", WORKER_LABEL, CONSUMER, self.llm.mode)
        # First finish anything this consumer had claimed before a restart.
        for _, entries in self.r.xreadgroup(GROUP, CONSUMER, {STREAM: "0"}) or []:
            for entry_id, fields in entries:
                self.handle(entry_id, fields)
        last_cleanup = 0.0
        while True:
            self.take_over()
            if time.monotonic() - last_cleanup > 60:
                self.remove_stale_consumers()
                last_cleanup = time.monotonic()
            try:
                batches = self.r.xreadgroup(GROUP, CONSUMER, {STREAM: ">"}, count=1, block=5000)
            except redis.ConnectionError:
                log.warning("lost Redis connection; retrying")
                time.sleep(2)
                continue
            for _, entries in batches or []:
                for entry_id, fields in entries:
                    self.handle(entry_id, fields)


if __name__ == "__main__":
    Worker().run()
