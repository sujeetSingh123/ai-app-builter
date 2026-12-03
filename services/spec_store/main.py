"""Spec store: keeps every version of every app spec, in SQLite, on two nodes.

Versions are append-only. A writer says which version it started from
(`base_version`); if someone else saved a newer version in the meantime the
save is rejected with 409 and the writer must re-read and try again. This
compare-and-set keeps two writers from silently overwriting each other.

Two more guards cover a worker that stalls and is replaced (see
common/locks.py and services/worker/main.py):
  * Idempotent saves: a save may carry the id of the task that produced it.
    A second save for the same task (the stalled worker waking up, or the
    worker that took over) gets the first one's version back instead of
    adding another.
  * Fencing tokens: a save may carry the lock it was made under and that
    lock's fencing token. A token lower than one already accepted for the
    same lock is refused with 412, because its lease has since passed to
    another holder.

Replication (main + backup)
---------------------------
Two spec-store nodes run side by side, each with its own SQLite file
(SPEC_STORE_NODES lists both). One is the *main*; the other is the *backup*.

  * Who is main: the Redis key `spec-store:primary` = "<node>:<epoch>",
    with a 6 s expiry. The main renews it every second. The epoch comes
    from the counter `spec-store:epoch` and goes up by one at every
    takeover, so it works as a fencing token for the main itself.
  * Up-to-date set: the Redis set `spec-store:uptodate` names the nodes
    that hold every confirmed write. Only a node in this set may become
    main, so a backup that is missing data is never promoted.
  * Writes: the main makes the change inside a SQLite transaction, sends
    the changed rows to the backup, and commits only after the backup
    has stored them. Only then does the client get its answer, so a
    confirmed save is always on both nodes.
  * Backup unreachable: the main removes the backup from the up-to-date
    set (atomically checking it still holds the lease), commits, and
    keeps working alone. This favours availability, and it is safe because
    a node outside the set can never take over. When the backup is back,
    the main sends it a full snapshot and adds it to the set again.
  * Failure detection: if the main stops renewing (crash, node loss,
    cut off from Redis), the lease expires and the backup takes it with
    a higher epoch. The backup checks once a second, so takeover takes
    about 6-7 s.
  * Split brain: the backup refuses rows stamped with an epoch lower than
    the highest it has seen (409), and a main that gets that answer steps
    down and rolls its transaction back. A main also stops answering as
    soon as its last successful renewal is older than 80% of the lease,
    so an old main cut off from Redis goes quiet before the backup can
    take over.
  * Finding the main: a backup answers every client request with 503 and
    the header `X-Spec-Store-Role: backup`. Clients use
    common/spec_client.py, which tries the other node.

Without SPEC_STORE_NODES the store runs alone, as before (no Redis needed).

All endpoints are internal (service-to-service only).
"""

import json
import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
import redis
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from common.security import internal_headers, require_internal
from common.spec import SpecError, validate_spec

log = logging.getLogger("spec_store")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per replicated write is noise
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

DB_PATH = os.environ.get("SPEC_DB_PATH", "/data/specs.db")
APP_STATUSES = ("building", "review", "live", "failed")
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")

# "id=url,id=url". This node's id is SPEC_STORE_ID, or the hostname (the pod
# name in Kubernetes); the peer is the other entry.
NODES: Dict[str, str] = {}
for _item in os.environ.get("SPEC_STORE_NODES", "").split(","):
    if "=" in _item:
        _k, _v = _item.split("=", 1)
        NODES[_k.strip()] = _v.strip().rstrip("/")
NODE_ID = os.environ.get("SPEC_STORE_ID") or socket.gethostname()
REPLICATED = len(NODES) >= 2
if REPLICATED and NODE_ID not in NODES:
    raise SystemExit(f"SPEC_STORE_ID {NODE_ID!r} is not in SPEC_STORE_NODES {list(NODES)}")
PEER_ID = next((n for n in NODES if n != NODE_ID), "")
PEER_URL = NODES.get(PEER_ID, "")

LEASE_MS = int(os.environ.get("SPEC_STORE_LEASE_MS", "6000"))
TICK_S = float(os.environ.get("SPEC_STORE_TICK_S", "1"))
SERVE_FRACTION = 0.8           # stop answering when the lease may be about to expire
BOOTSTRAP_WAIT_S = float(os.environ.get("SPEC_STORE_BOOTSTRAP_WAIT", "30"))
PEER_TIMEOUT_S = 3.0

K_PRIMARY = "spec-store:primary"
K_EPOCH = "spec-store:epoch"
K_UPTODATE = "spec-store:uptodate"
ROLE_HEADER = "X-Spec-Store-Role"

# Take the lease if it is free and this node is up to date. ARGV[3] = "1"
# allows the very first takeover, when no epoch exists yet.
# Returns the new epoch; 0 = someone holds it; -1 = not up to date; -2 = first
# takeover not allowed yet.
_ACQUIRE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if redis.call('EXISTS', KEYS[2]) == 0 then
  if ARGV[3] ~= '1' then return -2 end
elseif redis.call('SISMEMBER', KEYS[3], ARGV[1]) == 0 then
  return -1
end
local epoch = redis.call('INCR', KEYS[2])
redis.call('SET', KEYS[1], ARGV[1] .. ':' .. epoch, 'PX', ARGV[2])
redis.call('DEL', KEYS[3])
redis.call('SADD', KEYS[3], ARGV[1])
return epoch
"""
_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
return 0
"""
# Change the up-to-date set, but only while we still hold the lease.
# ARGV[1] our lease value, ARGV[2] 'add' or 'remove', ARGV[3] node id.
_SET_UPTODATE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == 'add' then redis.call('SADD', KEYS[2], ARGV[3]) else redis.call('SREM', KEYS[2], ARGV[3]) end
return 1
"""

app = FastAPI(title="spec-store", dependencies=[Depends(require_internal)])
# sqlite3 connections must not be shared between threads, and FastAPI runs
# sync endpoints on a thread pool, so each thread opens its own connection.
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error TEXT,
    latest_version INTEGER NOT NULL DEFAULT 0,
    approved_version INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    app_id TEXT NOT NULL REFERENCES apps(id),
    version INTEGER NOT NULL,
    spec TEXT NOT NULL,
    author TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (app_id, version)
);
CREATE INDEX IF NOT EXISTS apps_owner ON apps(owner_id);
CREATE TABLE IF NOT EXISTS fences (
    app_id TEXT NOT NULL,
    lock_key TEXT NOT NULL,
    fence INTEGER NOT NULL,
    PRIMARY KEY (app_id, lock_key)
);
CREATE TABLE IF NOT EXISTS node_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Added after week 10; run on every start so older databases get it too.
MIGRATIONS = [
    ("versions", "task_id", "ALTER TABLE versions ADD COLUMN task_id TEXT"),
]
TASK_INDEX = ("CREATE UNIQUE INDEX IF NOT EXISTS versions_task"
              " ON versions(app_id, task_id) WHERE task_id IS NOT NULL")

# Replicated tables and their columns. Rows from the peer are checked against
# these names before they go into SQL.
TABLES = {
    "apps": ("id", "owner_id", "name", "prompt", "status", "error", "latest_version",
             "approved_version", "created_at", "updated_at"),
    "versions": ("app_id", "version", "spec", "author", "message", "created_at", "task_id"),
    "fences": ("app_id", "lock_key", "fence"),
}


def db() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        _local.conn = conn
    return conn


# ------------------------------------------------------------ node state

class Node:
    """This node's role. `lock` guards the fields; `write_lock` serialises
    every write on the main (client saves and snapshots), so the backup
    receives changes in the order the main committed them."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.role = "primary" if not REPLICATED else "backup"
        self.epoch = 0
        self.renewed_at = 0.0          # monotonic time the last successful renew was *sent*
        self.peer_in_sync = False      # main only: is the peer in the up-to-date set
        self.started = time.monotonic()
        self.r = redis.Redis.from_url(REDIS_URL, decode_responses=True,
                                      socket_timeout=2, socket_connect_timeout=2) if REPLICATED else None
        self.peer = httpx.Client(base_url=PEER_URL, timeout=PEER_TIMEOUT_S,
                                 headers=internal_headers()) if REPLICATED else None

    @property
    def lease_value(self) -> str:
        return f"{NODE_ID}:{self.epoch}"

    def serving(self) -> bool:
        """True if this node may answer clients right now."""
        if not REPLICATED:
            return True
        with self.lock:
            return (self.role == "primary"
                    and time.monotonic() - self.renewed_at < LEASE_MS / 1000.0 * SERVE_FRACTION)

    def step_down(self, why: str) -> None:
        with self.lock:
            if self.role == "primary":
                log.warning("stepping down as main (epoch %d): %s", self.epoch, why)
            self.role = "backup"
            self.peer_in_sync = False

    # ---- lease loop (one background thread)

    def run(self) -> None:
        while True:
            try:
                self.tick()
            except redis.RedisError as exc:
                log.warning("Redis unreachable: %s", exc)
            except Exception:  # never let the loop die
                log.exception("lease loop error")
            if self.role == "primary" and time.monotonic() - self.renewed_at > LEASE_MS / 1000.0:
                self.step_down("could not renew the lease in time")
            time.sleep(TICK_S)

    def tick(self) -> None:
        if self.role == "primary":
            sent = time.monotonic()
            if self.r.eval(_RENEW, 1, K_PRIMARY, self.lease_value, LEASE_MS):
                with self.lock:
                    self.renewed_at = sent
            else:
                self.step_down(f"lease lost to {self.r.get(K_PRIMARY) or 'nobody'}")
            return
        allow_first = "1" if self.may_bootstrap() else "0"
        sent = time.monotonic()
        epoch = int(self.r.eval(_ACQUIRE, 3, K_PRIMARY, K_EPOCH, K_UPTODATE,
                                NODE_ID, LEASE_MS, allow_first))
        if epoch > 0:
            with self.lock:
                self.role, self.epoch, self.renewed_at = "primary", epoch, sent
                self.peer_in_sync = False
                set_meta("max_epoch", epoch)
            log.info("now the MAIN spec store (epoch %d); %s must resync", epoch, PEER_ID)

    def may_bootstrap(self) -> bool:
        """Only asked when no epoch exists yet (first start of the cluster).
        The node with more data goes first, so a fresh empty node never
        overwrites a node that already holds specs."""
        if self.r.exists(K_EPOCH):
            return False
        mine = row_count()
        try:
            theirs = self.peer.get("/replication/status").json()["rows"]
        except (httpx.HTTPError, ValueError, KeyError):
            # Peer not up. Go first if we have data, or after waiting a while.
            return mine > 0 or time.monotonic() - self.started > BOOTSTRAP_WAIT_S
        return (mine, PEER_ID) > (theirs, NODE_ID)

    # ---- resync loop (second background thread)

    def run_resync(self) -> None:
        while True:
            time.sleep(2)
            try:
                if self.role == "primary" and not self.peer_in_sync:
                    self.push_snapshot()
            except Exception as exc:
                log.info("backup %s not resynced yet: %s", PEER_ID, exc)

    def push_snapshot(self) -> None:
        with self.write_lock:
            if not self.serving():
                return
            conn = db()
            snap = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in TABLES}
            resp = self.peer.post("/replication/snapshot",
                                  json={"epoch": self.epoch, "source": NODE_ID, "tables": snap},
                                  timeout=30)
            if resp.status_code == 409:
                self.step_down("peer has seen a newer epoch")
                return
            resp.raise_for_status()
            if not self.r.eval(_SET_UPTODATE, 2, K_PRIMARY, K_UPTODATE, self.lease_value, "add", PEER_ID):
                self.step_down("lease lost during resync")
                return
            with self.lock:
                self.peer_in_sync = True
        log.info("backup %s is in sync (%d versions copied)", PEER_ID, len(snap["versions"]))

    # ---- called inside every write transaction on the main

    def replicate(self, changes: Dict[str, List[Dict[str, Any]]]) -> None:
        """Copy `changes` to the backup before the caller commits. Raises 503
        (so the caller rolls back) if this node turns out not to be main."""
        if not REPLICATED:
            return
        if self.peer_in_sync:
            try:
                resp = self.peer.post("/replication/apply",
                                      json={"epoch": self.epoch, "source": NODE_ID, "tables": changes})
                if resp.status_code == 200:
                    return
                if resp.status_code == 409:
                    self.step_down("backup has seen a newer epoch")
                    raise not_main()
                why = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                why = str(exc) or type(exc).__name__
            log.warning("backup %s unreachable (%s); continuing without it until it resyncs", PEER_ID, why)
            with self.lock:
                self.peer_in_sync = False
            try:
                ok = self.r.eval(_SET_UPTODATE, 2, K_PRIMARY, K_UPTODATE, self.lease_value, "remove", PEER_ID)
            except redis.RedisError:
                ok = 0
            if not ok:
                self.step_down("could not confirm the lease while dropping the backup")
                raise not_main()
            return
        # Backup already marked out of date: just make sure we are still main.
        try:
            still_main = self.r.get(K_PRIMARY) == self.lease_value
        except redis.RedisError:
            still_main = False
        if not still_main:
            self.step_down("lease no longer ours")
            raise not_main()


node = Node()


def not_main() -> HTTPException:
    return HTTPException(503, "this spec store is not the main", headers={ROLE_HEADER: "backup"})


def require_main() -> None:
    if not node.serving():
        raise not_main()


def set_meta(key: str, value: Any) -> None:
    db().execute("INSERT INTO node_meta (key, value) VALUES (?, ?)"
                 " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, str(value)))


def get_meta(key: str, default: str = "0") -> str:
    row = db().execute("SELECT value FROM node_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def row_count() -> int:
    conn = db()
    return sum(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("apps", "versions"))


def rows(sql_text: str, params: Tuple) -> List[Dict[str, Any]]:
    return [dict(r) for r in db().execute(sql_text, params)]


def app_row(app_id: str) -> Dict[str, Any]:
    row = db().execute("SELECT * FROM apps WHERE id = ?", (app_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "no such app")
    return dict(row)


def version_row(app_id: str, version: int) -> Dict[str, Any]:
    row = db().execute(
        "SELECT * FROM versions WHERE app_id = ? AND version = ?", (app_id, version)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "no such version")
    out = dict(row)
    out["spec"] = json.loads(out["spec"])
    return out


class write_txn:
    """`with write_txn() as conn:` on the main: serialised, BEGIN IMMEDIATE,
    and committed only after the caller's node.replicate() succeeded."""

    def __enter__(self) -> sqlite3.Connection:
        node.write_lock.acquire()
        if not node.serving():
            node.write_lock.release()
            raise not_main()
        self.conn = db()
        # BEGIN IMMEDIATE takes SQLite's write lock up front, so the version
        # check and the insert happen as one step even across threads.
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")
        finally:
            node.write_lock.release()


@app.middleware("http")
async def role_header(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault(ROLE_HEADER, node.role)
    return resp


@app.on_event("startup")
def startup() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = db()
    conn.executescript(SCHEMA)
    for table, column, ddl in MIGRATIONS:
        if column not in [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]:
            conn.execute(ddl)
    conn.execute(TASK_INDEX)
    if REPLICATED:
        threading.Thread(target=node.run, name="lease", daemon=True).start()
        threading.Thread(target=node.run_resync, name="resync", daemon=True).start()
        log.info("spec store %s ready at %s (peer %s at %s); starting as backup",
                 NODE_ID, DB_PATH, PEER_ID, PEER_URL)
    else:
        log.info("spec store ready at %s (single node, no backup)", DB_PATH)


@app.get("/health")
def health():
    return {"ok": True, "node": NODE_ID, "role": node.role}


# ------------------------------------------------------------ replication

@app.get("/replication/status")
def replication_status(app_id: Optional[str] = None):
    """This node's role and data, readable on either node (for tests and demos)."""
    conn = db()
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
    out = {"node": NODE_ID, "role": node.role, "serving": node.serving(), "epoch": node.epoch,
           "max_epoch_seen": int(get_meta("max_epoch")), "peer": PEER_ID,
           "peer_in_sync": node.peer_in_sync if node.role == "primary" else None,
           "rows": counts["apps"] + counts["versions"], "counts": counts}
    if app_id:
        out["versions"] = [r[0] for r in conn.execute(
            "SELECT version FROM versions WHERE app_id = ? ORDER BY version", (app_id,))]
    return out


class Replicated(BaseModel):
    epoch: int
    source: str = ""
    tables: Dict[str, List[Dict[str, Any]]]


def check_epoch(epoch: int, source: str) -> None:
    """Called on the receiving node: refuse anything from an older main."""
    with node.lock:
        seen = int(get_meta("max_epoch"))
        if epoch < seen or (node.role == "primary" and epoch <= node.epoch):
            log.warning("refused rows from %s with old epoch %d (seen %d)", source, epoch, seen)
            raise HTTPException(409, {"stale_epoch": epoch, "seen": max(seen, node.epoch)})
        if node.role == "primary":
            node.step_down(f"a main with newer epoch {epoch} exists")
        if epoch > seen:
            set_meta("max_epoch", epoch)


def upsert(conn: sqlite3.Connection, tables: Dict[str, List[Dict[str, Any]]]) -> int:
    n = 0
    for table, items in tables.items():
        cols = TABLES.get(table)
        if cols is None:
            raise HTTPException(400, f"unknown table {table}")
        for item in items:
            names = [c for c in cols if c in item]
            column_list = ", ".join(names)
            placeholders = ", ".join("?" * len(names))
            conn.execute(f"INSERT OR REPLACE INTO {table} ({column_list}) VALUES ({placeholders})",
                         [item[c] for c in names])
            n += 1
    return n


@app.post("/replication/apply")
def replication_apply(body: Replicated):
    check_epoch(body.epoch, body.source)
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = upsert(conn, body.tables)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"applied": n}


@app.post("/replication/snapshot")
def replication_snapshot(body: Replicated):
    check_epoch(body.epoch, body.source)
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("fences", "versions", "apps"):
            conn.execute(f"DELETE FROM {table}")
        n = upsert(conn, {t: body.tables.get(t, []) for t in ("apps", "versions", "fences")})
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    log.info("replaced local data with a snapshot from the main (epoch %d, %d rows)", body.epoch, n)
    return {"applied": n}


# ------------------------------------------------------------ client API
# Every route below is answered only by the main.

class NewApp(BaseModel):
    owner_id: int
    name: str
    prompt: str = ""
    status: str = "building"


@app.post("/apps", status_code=201, dependencies=[Depends(require_main)])
def create_app(body: NewApp):
    if body.status not in APP_STATUSES:
        raise HTTPException(400, "bad status")
    app_id = uuid.uuid4().hex[:12]
    now = time.time()
    with write_txn() as conn:
        conn.execute(
            "INSERT INTO apps (id, owner_id, name, prompt, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (app_id, body.owner_id, body.name, body.prompt, body.status, now, now),
        )
        node.replicate({"apps": rows("SELECT * FROM apps WHERE id = ?", (app_id,))})
    return app_row(app_id)


@app.get("/apps", dependencies=[Depends(require_main)])
def list_apps(owner_id: int):
    found = db().execute(
        "SELECT * FROM apps WHERE owner_id = ? ORDER BY created_at DESC", (owner_id,)
    ).fetchall()
    return [dict(r) for r in found]


@app.get("/apps/{app_id}", dependencies=[Depends(require_main)])
def get_app(app_id: str):
    return app_row(app_id)


class AppPatch(BaseModel):
    name: Optional[str] = None
    status: Optional[str] = None
    error: Optional[str] = None
    approved_version: Optional[int] = None


@app.patch("/apps/{app_id}", dependencies=[Depends(require_main)])
def patch_app(app_id: str, body: AppPatch):
    changes = body.model_dump(exclude_unset=True)
    if "status" in changes and changes["status"] not in APP_STATUSES:
        raise HTTPException(400, "bad status")
    if not changes:
        return app_row(app_id)
    changes["updated_at"] = time.time()
    assignments = ", ".join(f"{k} = ?" for k in changes)  # keys come from the pydantic model only
    with write_txn() as conn:
        app_row(app_id)
        conn.execute(f"UPDATE apps SET {assignments} WHERE id = ?", (*changes.values(), app_id))
        node.replicate({"apps": rows("SELECT * FROM apps WHERE id = ?", (app_id,))})
    return app_row(app_id)


class NewVersion(BaseModel):
    spec: Dict[str, Any]
    base_version: int
    author: str
    message: str = ""
    task_id: Optional[str] = None   # makes the save idempotent per task
    lock_key: Optional[str] = None  # lock the save was made under ...
    fence: Optional[int] = None     # ... and that lock's fencing token


@app.post("/apps/{app_id}/versions", status_code=201, dependencies=[Depends(require_main)])
def save_version(app_id: str, body: NewVersion, response: Response):
    try:
        validate_spec(body.spec)
    except SpecError as exc:
        raise HTTPException(422, {"errors": exc.errors})
    now = time.time()
    with write_txn() as conn:
        row = conn.execute("SELECT latest_version FROM apps WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "no such app")
        if body.task_id:
            done = conn.execute("SELECT version FROM versions WHERE app_id = ? AND task_id = ?",
                                (app_id, body.task_id)).fetchone()
            if done is not None:
                log.info("app %s: task %s already saved version %d; not saving again",
                         app_id, body.task_id, done["version"])
                response.status_code = 200
                return {"app_id": app_id, "version": done["version"], "duplicate": True}
        if body.lock_key and body.fence is not None:
            seen = conn.execute("SELECT fence FROM fences WHERE app_id = ? AND lock_key = ?",
                                (app_id, body.lock_key)).fetchone()
            if seen is not None and body.fence < seen["fence"]:
                raise HTTPException(412, {"stale_fence": body.fence, "accepted_fence": seen["fence"]})
            conn.execute(
                "INSERT INTO fences (app_id, lock_key, fence) VALUES (?, ?, ?)"
                " ON CONFLICT (app_id, lock_key) DO UPDATE SET fence = excluded.fence",
                (app_id, body.lock_key, body.fence))
        current = row["latest_version"]
        if body.base_version != current:
            raise HTTPException(409, {"latest_version": current})
        new = current + 1
        conn.execute(
            "INSERT INTO versions (app_id, version, spec, author, message, created_at, task_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (app_id, new, json.dumps(body.spec), body.author, body.message, now, body.task_id),
        )
        conn.execute(
            "UPDATE apps SET latest_version = ?, name = ?, updated_at = ? WHERE id = ?",
            (new, body.spec.get("name", ""), now, app_id),
        )
        node.replicate({
            "apps": rows("SELECT * FROM apps WHERE id = ?", (app_id,)),
            "versions": rows("SELECT * FROM versions WHERE app_id = ? AND version = ?", (app_id, new)),
            "fences": rows("SELECT * FROM fences WHERE app_id = ?", (app_id,)),
        })
    log.info("app %s: saved version %d by %s", app_id, new, body.author)
    return {"app_id": app_id, "version": new}


@app.get("/apps/{app_id}/versions", dependencies=[Depends(require_main)])
def list_versions(app_id: str):
    app_row(app_id)
    found = db().execute(
        "SELECT version, author, message, created_at FROM versions WHERE app_id = ? ORDER BY version DESC",
        (app_id,),
    ).fetchall()
    return [dict(r) for r in found]


@app.get("/apps/{app_id}/versions/latest", dependencies=[Depends(require_main)])
def latest_version(app_id: str):
    latest = app_row(app_id)["latest_version"]
    if latest == 0:
        raise HTTPException(404, "app has no versions yet")
    return version_row(app_id, latest)


@app.get("/apps/{app_id}/versions/{version}", dependencies=[Depends(require_main)])
def get_version(app_id: str, version: int):
    return version_row(app_id, version)
