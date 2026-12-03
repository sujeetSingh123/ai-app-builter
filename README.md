# AI-Built App Builder (CSCI 5150 term project)

Describe a business app in plain words ("create an inventory tracking system")
and AI agent workers build it: an orchestrator splits the request into tasks,
workers ask Claude to fill in an **app spec** (tables + screens), the user
approves the tables, and the platform creates them in PostgreSQL and renders a
working list / detail / form app from the spec.

All four concepts from the proposal are implemented and tested:

| Concept | What shows it |
|---|---|
| Fault tolerance | Workers check in every 5 s; a dead worker's task is taken over (`XAUTOCLAIM`); LLM calls retried with backoff; Kubernetes restarts crashed pods |
| Replication | Spec store main + backup with a lease in Redis and automatic takeover; PostgreSQL streaming replica, promoted by hand |
| Coordination | Leased locks with fencing tokens; idempotent saves; compare-and-set versions |
| Security | scrypt + JWT; one PostgreSQL role per app; spec-only SQL; network policies |

**Design document: [docs/design.md](docs/design.md)** · **Slides: [docs/final-presentation.pptx](docs/final-presentation.pptx)**. Earlier reports:
[weeks 7–10](docs/progress-weeks-7-10.md),
[progress check-in](docs/progress-check-in.md),
[response to the proposal feedback](docs/proposal-feedback-response.md).

## Services

| Service | Code | What it does |
|---|---|---|
| Web UI + gateway | `web/` | React app (Vite) served by nginx; nginx routes `/api/auth`, `/api/apps`, `/api/data` and blocks every `*/internal/*` path |
| Auth | `services/auth/` | Register / log in. scrypt password hashes in PostgreSQL (`auth.users`); issues JWTs the other services verify locally |
| Orchestrator | `services/orchestrator/` | Turns a prompt into tasks on the Redis Stream, tracks progress, handles approval and change requests |
| Task queue + locks | Redis 7 | Stream `tasks`, consumer group `workers`: a task stays pending until a worker acknowledges it. Also holds the leased locks and the fencing-token counter (`common/locks.py`) |
| Agent worker | `services/worker/` | Takes a task, locks the part it edits, asks Claude (or the replay fixtures) for it, validates it, saves a new version. Checks in every 5 s; takes over tasks of workers that stop checking in (`XAUTOCLAIM`) |
| Spec store (main + backup) | `services/spec_store/` | Every version of every app spec in SQLite, on two nodes. The main holds a lease in Redis and copies each write to the backup before confirming it; the backup takes over when the lease expires. Compare-and-set saves (409 on conflict), one save per task id, stale fencing tokens refused (412) |
| Query executor | `services/query_executor/` | The only service that touches app data: one PostgreSQL schema and role per app, every query runs as that app's role (`SET LOCAL ROLE`) with a statement timeout; parameterised CRUD limited to the approved spec's tables/fields |
| PostgreSQL 16 (primary + replica) | `db/` | Separate login roles: `auth_svc` (auth schema only), `executor_svc` (creates one NOLOGIN role per app; cannot read app data without switching to it), `replicator` (streaming only). `postgres-replica` streams every change; services list both servers and use the writable one |

Shared code lives in `common/` (`spec.py` is the spec format and validator,
`security.py` the JWT and service-to-service token checks, `locks.py` the
leased locks, `spec_client.py` the client that finds the spec-store main).

## Run it

**Full step-by-step guide: [RUNNING.md](RUNNING.md)**. It covers prerequisites,
Compose, using the app, LLM modes, tests, the failure demo, Kubernetes,
front-end dev mode, and troubleshooting. Quick start:

Requires Docker with Compose v2.

```bash
cp .env.example .env          # change the secrets for anything but local use
docker compose up -d --build
open http://localhost:8080
```

Register, then type **create an inventory tracking system** and press *Build it*.
The tasks tick off, then *Approve tables*, then *Open app*. Try the change prompt
**add a reorder level field to products** afterwards.

You can also import the hand-written spec from the dashboard (*Or import a
hand-written spec → Load inventory example*). It runs without any LLM.

## Run it on Kubernetes (minikube)

Manifests are in `k8s/`. Every service runs in namespace `appbuilder`:

| Workload | Kind | Replicas | Why |
|---|---|---|---|
| auth, orchestrator, query-executor, web | Deployment | 2 each | stateless; a Service spreads requests across pods |
| worker | StatefulSet + HPA | 3–6 | each worker's Redis consumer name is its pod name; a StatefulSet keeps the name (`worker-0`…) across restarts, so a restarted worker finishes the tasks it had claimed (a worker that never returns has its tasks taken over by the others). `k8s/worker-autoscaler.yaml` adds workers under load |
| spec-store | StatefulSet | 2 | main + backup, each with its own SQLite PersistentVolume, on different nodes |
| postgres, postgres-replica | StatefulSet | 1 each | primary and streaming replica, on different nodes |
| redis | StatefulSet | 1 | append-only file on a PersistentVolume |

Pod anti-affinity spreads replicas over the nodes (main and backup copies
never share a node when there is more than one).

```bash
cp .env.example .env                       # secrets go into the Secret "appbuilder-env"
minikube start -p appbuilder --nodes 3 --cpus 2 --memory 2200m --cni=calico   # Calico enforces k8s/network-policy.yaml
MINIKUBE_PROFILE=appbuilder k8s/deploy.sh  # builds images, loads them into every node, applies, waits
kubectl -n appbuilder port-forward svc/web 8080:80
python3 scripts/smoke_test.py              # same 31 checks
kubectl -n appbuilder exec -i deploy/orchestrator -- python - < tests/spec_store_race.py
```

Only `web` is reachable from outside the cluster, and
`k8s/network-policy.yaml` limits which pods may connect to which inside it
(enforced only with a policy-aware network plugin such as Calico). The worker reads its replay
fixtures from a read-only ConfigMap, so record new ones with Docker Compose
(`LLM_MODE=record`) and then rerun `k8s/deploy.sh`. Stop the Compose stack
(`docker compose stop`) before using minikube, since both want port 8080 and memory.

## LLM modes

Set `LLM_MODE` in `.env`:

| Mode | Behaviour |
|---|---|
| `replay` (default) | Never calls the API. Answers come from `fixtures/llm/*.json`, keyed by a hash of the prompt text. An unrecorded prompt fails the task with a clear message. |
| `record` | Calls Claude (`LLM_MODEL`, default `claude-opus-5-5`) and saves every answer into `fixtures/llm/`, so the same prompts replay later. Needs `ANTHROPIC_API_KEY`. |
| `live` | Calls Claude every time. Needs `ANTHROPIC_API_KEY`. |

`LLM_REPLAY_DELAY=<seconds>` makes each replayed answer take that long, so
there is time to kill a worker in the middle of a task during the failure
demo.

`python3 scripts/make_fixtures.py` regenerates the inventory fixtures from
`examples/inventory.json`.

## Tests

```bash
python3 -m unittest discover tests                                   # spec format + replay (stdlib only)
python3 scripts/smoke_test.py                                        # 31 end-to-end checks against the running stack
docker compose exec -T orchestrator python - < tests/spec_store_race.py   # concurrent saves to the spec store
docker compose exec -T worker python - < tests/locks_and_fencing.py       # leases, fencing tokens, idempotent saves
docker compose exec -T query-executor python - < tests/query_executor_security.py  # 23 attacks: gateway + inside PostgreSQL
```

Failure demos (each ends with a PASS/FAIL summary):

```bash
python3 scripts/failure_demo.py           # kill a worker mid-task; another takes over
python3 scripts/spec_store_failover.py    # kill the spec-store main twice while saving; nothing lost
python3 scripts/postgres_failover.py      # kill PostgreSQL, promote the replica; then run it with --reset
```

A database created before per-app roles and the replica needs two
statements (the query executor says so and exits if the first is missing;
`k8s/deploy.sh` runs both itself):

```bash
docker compose exec postgres psql -U postgres -d appbuilder -c "ALTER ROLE executor_svc CREATEROLE"
docker compose exec postgres psql -U postgres -d appbuilder -c "CREATE ROLE replicator REPLICATION LOGIN PASSWORD 'replication-dev-password'"
```

## App spec format

```json
{
  "name": "Inventory Tracker",
  "description": "…",
  "tables": [
    {"name": "products", "label": "Products", "fields": [
      {"name": "sku", "label": "SKU", "type": "text", "required": true},
      {"name": "supplier_id", "label": "Supplier", "type": "reference", "ref": "suppliers"}
    ]}
  ],
  "screens": [
    {"id": "products_list", "type": "list", "table": "products", "title": "Products", "columns": ["sku"]},
    {"id": "products_detail", "type": "detail", "table": "products", "title": "Product", "fields": ["sku"]},
    {"id": "products_form", "type": "form", "table": "products", "title": "Product", "fields": ["sku"]}
  ]
}
```

Field types: `text`, `longtext`, `integer`, `decimal`, `boolean`, `date`,
`choice` (+`options`), `reference` (+`ref`). Every table gets `id`,
`created_at`, `updated_at` automatically. Full rules: `common/spec.py`. Full
example: `examples/inventory.json`.

## Layout

```
common/              shared spec validator, token helpers, leased locks
services/<name>/     one FastAPI service per folder (Dockerfile.python builds any of them)
web/                 React UI, nginx gateway config
db/                  PostgreSQL roles and schemas, pg_hba.conf, replica entrypoint
examples/            hand-written inventory app spec
fixtures/llm/        saved LLM answers for replay mode
scripts/             fixture generator, smoke test, demo, failure demos
tests/               unit tests, spec-store race test, lock/fencing test, query-executor security test
docs/                design document, progress reports, response to proposal feedback
RUNNING.md           how to run, test and demo everything
```
