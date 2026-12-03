"""Query executor: the only service that touches generated apps' data.

Each app gets its own PostgreSQL schema, "app_<app id>", holding one table
per spec table. The executor:
  * creates or extends those tables when the orchestrator says a spec was
    approved (POST /internal/provision);
  * serves list/get/create/update/delete for records, for the app's owner.

How queries are kept inside the app's own tables, outermost check first:
  1. The caller's JWT must belong to the app's owner (else 404).
  2. Table and column names come only from the app's *approved* spec, never
     from the request or the LLM. A request naming anything else gets
     404/422. Names are quoted with psycopg's sql.Identifier.
  3. Every value is a bound parameter, never pasted into SQL text.
  4. The database enforces it too. Each app has its own NOLOGIN role,
     "app_<id>", which owns schema "app_<id>" and nothing else. Every query
     runs inside a transaction after `SET LOCAL ROLE app_<id>`, so even a
     bug in steps 1-3 cannot reach another app's schema or the "auth"
     schema: PostgreSQL answers "permission denied". The executor's own
     login (executor_svc) is a member of each app role with INHERIT FALSE,
     so it has no access to app data except through SET ROLE.
  5. Each query has a statement timeout (QUERY_TIMEOUT_MS), so one slow
     query cannot tie up the database.
"""

import datetime
import logging
import os
import re
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException
from psycopg import sql
from psycopg.rows import dict_row
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel

from common import spec_client
from common.security import current_user, internal_headers, require_internal
from common.spec import SpecError, find_table, validate_spec

log = logging.getLogger("query_executor")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

DATABASE_URL = os.environ["EXECUTOR_DATABASE_URL"]
SPEC_STORE_URL = spec_client.SPEC_STORE_URL  # the client finds the current main
APP_ID_RE = re.compile(r"^[0-9a-f]{12}$")
MAX_TEXT = {"text": 1000, "longtext": 20000}
PAGE_MAX = 200
QUERY_TIMEOUT_MS = int(os.environ.get("QUERY_TIMEOUT_MS", "5000"))

# spec type -> (column DDL, information_schema.data_type)
PG_TYPES = {
    "text": ("TEXT", "text"),
    "longtext": ("TEXT", "text"),
    "choice": ("TEXT", "text"),
    "integer": ("BIGINT", "bigint"),
    "decimal": ("NUMERIC(18,4)", "numeric"),
    "boolean": ("BOOLEAN", "boolean"),
    "date": ("DATE", "date"),
    "reference": ("BIGINT", "bigint"),
}
SEARCHABLE = ("text", "longtext", "choice")

app = FastAPI(title="query-executor")

@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
def database_unavailable(request, exc):
    """No writable PostgreSQL server right now (for example during failover)."""
    return JSONResponse(status_code=503, content={"detail": "database unavailable, try again shortly"})

# check: test each connection before handing it out, so connections to a
# PostgreSQL server that went away (failover to the replica) are replaced.
pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=False,
                      kwargs={"row_factory": dict_row}, check=ConnectionPool.check_connection,
                      timeout=5)  # with no writable server, answer an error in 5 s instead of 30
http = spec_client.client(timeout=15, headers=internal_headers())  # spec store only


@app.on_event("startup")
def startup() -> None:
    # Wait with plain connections: if pool.open(wait=True) times out,
    # psycopg_pool closes the pool for good and it can never be reopened.
    # (Docker Compose hid this by starting PostgreSQL first; Kubernetes
    # starts every pod at once.)
    for _ in range(60):
        try:
            psycopg.connect(DATABASE_URL, connect_timeout=5).close()
            break
        except psycopg.OperationalError as exc:  # database still starting
            log.info("waiting for PostgreSQL (%s)", exc)
            time.sleep(2)
    pool.open(wait=True, timeout=30)
    with pool.connection() as conn, conn.transaction():
        can_create = conn.execute(
            "SELECT rolcreaterole FROM pg_roles WHERE rolname = current_user").fetchone()["rolcreaterole"]
        if not can_create:
            raise RuntimeError(
                "executor_svc needs CREATEROLE to give each app its own role. On an existing database run: "
                "docker compose exec postgres psql -U postgres -d appbuilder "
                "-c \"ALTER ROLE executor_svc CREATEROLE\"")
        # Apps provisioned before per-app roles existed: move them over.
        old = conn.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname ~ '^app_[0-9a-f]{12}$'"
            " AND pg_get_userbyid(nspowner) = current_user").fetchall()
    for row in old:
        with pool.connection() as conn, conn.transaction():
            ensure_app_role(conn, row["nspname"][len("app_"):])
    if old:
        log.info("moved %d existing app schemas to per-app roles", len(old))


@app.get("/health")
def health():
    return {"ok": True}


def schema_name(app_id: str) -> str:
    if not APP_ID_RE.match(app_id):
        raise HTTPException(404, "no such app")
    return "app_" + app_id


def ensure_app_role(conn: psycopg.Connection, app_id: str) -> None:
    """Create the app's role and schema if needed, and make the role own them.
    Call inside a transaction."""
    name = schema_name(app_id)  # role and schema share the name app_<id>
    ident = sql.Identifier(name)
    # Two orchestrator replicas may approve at once; CREATE ROLE is not idempotent.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone() is None:
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(ident))
        # SET TRUE: we may switch to it. INHERIT FALSE: we do not get its
        # rights otherwise, so app data is reachable only through SET ROLE.
        conn.execute(sql.SQL("GRANT {} TO CURRENT_USER WITH INHERIT FALSE, SET TRUE").format(ident))
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(ident, ident))
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) AS o FROM pg_namespace WHERE nspname = %s",
                         (name,)).fetchone()["o"]
    if owner != name:  # schema made before per-app roles: hand it and its tables over
        # Tables first (the new owner needs CREATE on the schema to own them),
        # schema last (after that we can no longer see inside it).
        conn.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(ident, ident))
        for t in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s", (name,)).fetchall():
            # Also moves the id sequence, which the table owns.
            conn.execute(sql.SQL("ALTER TABLE {}.{} OWNER TO {}").format(
                ident, sql.Identifier(t["tablename"]), ident))
        conn.execute(sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(ident, ident))


@contextmanager
def as_app(app_id: str) -> Iterator[psycopg.Connection]:
    """A transaction running as the app's own role, with a statement timeout.
    SET LOCAL ends with the transaction, so pooled connections come back clean."""
    name = schema_name(app_id)
    try:
        with pool.connection() as conn, conn.transaction():
            try:
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(name)))
            except psycopg.errors.UndefinedObject:  # role made at approval time
                raise HTTPException(409, "app tables have not been created yet")
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(QUERY_TIMEOUT_MS),))
            yield conn
    except psycopg.errors.QueryCanceled:
        raise HTTPException(503, "query took too long")
    except psycopg.errors.InsufficientPrivilege:
        # Means steps 1-3 above let something through; the database stopped it.
        log.error("app %s: database refused a query outside the app's schema", app_id)
        raise HTTPException(403, "query outside this app's tables was refused")


# ------------------------------------------------------------ provisioning

class ProvisionBody(BaseModel):
    app_id: str
    spec: Dict[str, Any]


@app.post("/internal/provision", dependencies=[Depends(require_internal)])
def provision(body: ProvisionBody):
    """Create the app's schema/tables/columns. Safe to run again after a change:
    new tables and fields are added; nothing is dropped, so no data is lost."""
    try:
        validate_spec(body.spec, require_screens=True)
    except SpecError as exc:
        raise HTTPException(422, {"errors": exc.errors})
    schema = schema_name(body.app_id)
    with pool.connection() as conn, conn.transaction():
        ensure_app_role(conn, body.app_id)
        # The tables are created by, and owned by, the app's role.
        conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(schema)))
        for table in body.spec["tables"]:
            conn.execute(sql.SQL(
                "CREATE TABLE IF NOT EXISTS {}.{} ("
                " id BIGSERIAL PRIMARY KEY,"
                " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
                " updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            ).format(sql.Identifier(schema), sql.Identifier(table["name"])))

        existing = {
            (row["table_name"], row["column_name"]): row["data_type"]
            for row in conn.execute(
                "SELECT table_name, column_name, data_type FROM information_schema.columns"
                " WHERE table_schema = %s", (schema,)
            )
        }
        for table in body.spec["tables"]:
            for field in table["fields"]:
                ddl, data_type = PG_TYPES[field["type"]]
                have = existing.get((table["name"], field["name"]))
                if have is not None:
                    if have != data_type:
                        raise HTTPException(409, "%s.%s is already a %s column and cannot become %s"
                                            % (table["name"], field["name"], have, field["type"]))
                    continue
                column = sql.SQL("{} " + ddl).format(sql.Identifier(field["name"]))
                if field["type"] == "reference":
                    column = sql.SQL("{} REFERENCES {}.{}(id) ON DELETE SET NULL").format(
                        column, sql.Identifier(schema), sql.Identifier(field["ref"]))
                conn.execute(sql.SQL("ALTER TABLE {}.{} ADD COLUMN {}").format(
                    sql.Identifier(schema), sql.Identifier(table["name"]), column))
    log.info("provisioned %s (%d tables)", schema, len(body.spec["tables"]))
    return {"ok": True, "schema": schema}


# ------------------------------------------------------------ record access

def load_table(app_id: str, table_name: str, user: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Check ownership and return (schema, table definition from the approved spec)."""
    schema = schema_name(app_id)
    resp = http.get("%s/apps/%s" % (SPEC_STORE_URL, app_id))
    if resp.status_code == 404:
        raise HTTPException(404, "no such app")
    resp.raise_for_status()
    meta = resp.json()
    if meta["owner_id"] != user["id"]:
        raise HTTPException(404, "no such app")
    if not meta["approved_version"]:
        raise HTTPException(409, "app tables have not been approved yet")
    resp = http.get("%s/apps/%s/versions/%d" % (SPEC_STORE_URL, app_id, meta["approved_version"]))
    resp.raise_for_status()
    table = find_table(resp.json()["spec"], table_name)
    if table is None:
        raise HTTPException(404, "no such table")
    return schema, table


def coerce(field: Dict[str, Any], value: Any) -> Any:
    """Turn a JSON value into the Python value for this field, or raise ValueError."""
    if value is None or value == "":
        if field.get("required"):
            raise ValueError("is required")
        return None
    ftype = field["type"]
    if ftype in ("text", "longtext"):
        if not isinstance(value, str):
            raise ValueError("must be text")
        if len(value) > MAX_TEXT[ftype]:
            raise ValueError("is too long")
        return value
    if ftype == "choice":
        if value not in field["options"]:
            raise ValueError("must be one of %s" % ", ".join(field["options"]))
        return value
    if ftype in ("integer", "reference"):
        if isinstance(value, bool):
            raise ValueError("must be a whole number")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("must be a whole number")
        if isinstance(value, float) and value != number:
            raise ValueError("must be a whole number")
        if abs(number) >= 2 ** 63:
            raise ValueError("is too large")
        return number
    if ftype == "decimal":
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise ValueError("must be a number")
        if not number.is_finite() or abs(number) >= 10 ** 14:
            raise ValueError("must be a reasonable number")
        return number
    if ftype == "boolean":
        if isinstance(value, bool):
            return value
        if value in ("true", "false"):
            return value == "true"
        raise ValueError("must be true or false")
    if ftype == "date":
        try:
            return datetime.date.fromisoformat(str(value))
        except ValueError:
            raise ValueError("must be a date (YYYY-MM-DD)")
    raise ValueError("has an unsupported type")


def clean_record(table: Dict[str, Any], data: Dict[str, Any], partial: bool) -> Dict[str, Any]:
    fields = {f["name"]: f for f in table["fields"]}
    unknown = set(data) - set(fields)
    errors: Dict[str, str] = {name: "is not a field of this table" for name in unknown}
    values: Dict[str, Any] = {}
    for name, field in fields.items():
        if partial and name not in data:
            continue
        try:
            values[name] = coerce(field, data.get(name))
        except ValueError as exc:
            errors[name] = "%s %s" % (field["label"], exc)
    if errors:
        raise HTTPException(422, {"field_errors": errors})
    return values


def columns(table: Dict[str, Any]) -> sql.Composable:
    names = ["id", "created_at", "updated_at"] + [f["name"] for f in table["fields"]]
    return sql.SQL(", ").join(sql.Identifier(n) for n in names)


def write(app_id: str, query: sql.Composable, params: List[Any]) -> Optional[Dict[str, Any]]:
    try:
        with as_app(app_id) as conn:
            return conn.execute(query, params).fetchone()
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(422, "a referenced record does not exist")
    except psycopg.errors.UndefinedTable:
        raise HTTPException(409, "app tables have not been created yet")


@app.get("/apps/{app_id}/tables/{table_name}/records")
def list_records(app_id: str, table_name: str, limit: int = 50, offset: int = 0, q: str = "",
                 user=Depends(current_user)):
    schema, table = load_table(app_id, table_name, user)
    limit = max(1, min(limit, PAGE_MAX))
    offset = max(0, offset)
    where = sql.SQL("")
    params: List[Any] = []
    searchable = [f["name"] for f in table["fields"] if f["type"] in SEARCHABLE]
    if q and searchable:
        where = sql.SQL(" WHERE ") + sql.SQL(" OR ").join(
            sql.SQL("{} ILIKE %s").format(sql.Identifier(n)) for n in searchable)
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params = [pattern] * len(searchable)
    target = sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table_name))
    try:
        with as_app(app_id) as conn:
            total = conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(target) + where,
                                 params).fetchone()["n"]
            rows = conn.execute(
                sql.SQL("SELECT {} FROM {}").format(columns(table), target) + where
                + sql.SQL(" ORDER BY id DESC LIMIT %s OFFSET %s"),
                params + [limit, offset],
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(409, "app tables have not been created yet")
    return {"records": rows, "total": total, "limit": limit, "offset": offset}


@app.get("/apps/{app_id}/tables/{table_name}/records/{record_id}")
def get_record(app_id: str, table_name: str, record_id: int, user=Depends(current_user)):
    schema, table = load_table(app_id, table_name, user)
    row = write(app_id, sql.SQL("SELECT {} FROM {}.{} WHERE id = %s").format(
        columns(table), sql.Identifier(schema), sql.Identifier(table_name)), [record_id])
    if row is None:
        raise HTTPException(404, "no such record")
    return row


@app.post("/apps/{app_id}/tables/{table_name}/records", status_code=201)
def create_record(app_id: str, table_name: str, data: Dict[str, Any], user=Depends(current_user)):
    schema, table = load_table(app_id, table_name, user)
    values = clean_record(table, data, partial=False)
    query = sql.SQL("INSERT INTO {}.{} ({}) VALUES ({}) RETURNING {}").format(
        sql.Identifier(schema), sql.Identifier(table_name),
        sql.SQL(", ").join(sql.Identifier(n) for n in values),
        sql.SQL(", ").join(sql.Placeholder() for _ in values),
        columns(table),
    )
    return write(app_id, query, list(values.values()))


@app.put("/apps/{app_id}/tables/{table_name}/records/{record_id}")
def update_record(app_id: str, table_name: str, record_id: int, data: Dict[str, Any],
                  user=Depends(current_user)):
    schema, table = load_table(app_id, table_name, user)
    values = clean_record(table, data, partial=True)
    assignments = [sql.SQL("{} = %s").format(sql.Identifier(n)) for n in values]
    assignments.append(sql.SQL("updated_at = now()"))
    query = sql.SQL("UPDATE {}.{} SET {} WHERE id = %s RETURNING {}").format(
        sql.Identifier(schema), sql.Identifier(table_name),
        sql.SQL(", ").join(assignments), columns(table),
    )
    row = write(app_id, query, list(values.values()) + [record_id])
    if row is None:
        raise HTTPException(404, "no such record")
    return row


@app.delete("/apps/{app_id}/tables/{table_name}/records/{record_id}", status_code=204)
def delete_record(app_id: str, table_name: str, record_id: int, user=Depends(current_user)):
    schema, table = load_table(app_id, table_name, user)
    row = write(app_id, sql.SQL("DELETE FROM {}.{} WHERE id = %s RETURNING id").format(
        sql.Identifier(schema), sql.Identifier(table_name)), [record_id])
    if row is None:
        raise HTTPException(404, "no such record")
