# How to run the AI-Built App Builder

Step-by-step instructions for running the platform, using it, testing it,
and running the failure demo. For what each service does, see
[README.md](README.md).

There are two ways to run it:

| | Docker Compose | Kubernetes (minikube) |
|---|---|---|
| Use it for | Day-to-day development, the tests, the demo | The multi-replica deployment |
| Start-up time | About 1 minute | About 5 minutes |
| Section | [1](#1-run-with-docker-compose-recommended) | [6](#6-run-on-kubernetes-minikube) |

## Prerequisites

| Tool | Needed for | Check |
|---|---|---|
| Docker Desktop (Compose v2) | Everything | `docker compose version` |
| Python 3.8+ | Smoke test and demo scripts (standard library only, no `pip install`) | `python3 --version` |
| minikube + kubectl | Kubernetes only | `minikube version`, `kubectl version --client` |
| Node.js 18+ | Front-end development mode only | `node --version` |
| Anthropic API key | Live or record LLM mode only | none (replay mode works without one) |

Give Docker Desktop at least 4 GB of memory (Settings → Resources), or
8 GB for Kubernetes.

---

## 1. Run with Docker Compose (recommended)

```bash
cd final-project
cp .env.example .env                          # first time only
docker compose up -d --build --scale worker=3
```

- **What `.env` holds:** the database passwords, the JWT secret and the
  internal token. The defaults are fine on your laptop; change them for
  anything else.
- **What starts:** 12 containers: PostgreSQL and its replica, Redis, auth,
  two spec-store nodes (main and backup), orchestrator, query executor,
  3 workers, and the web gateway. The first build takes a few minutes.

Check that everything is up:

```bash
docker compose ps                  # every service "Up"; postgres and postgres-replica "(healthy)"
docker compose logs -f worker      # each worker logs "ready (LLM mode: replay)"
docker compose logs spec-store-1 spec-store-2 | grep -E "MAIN|in sync"   # one main, backup in sync
```

Then open **http://localhost:8080**.

## 2. Use the application

1. **Register** a username (3–40 characters) and a password (at least 8),
   then log in.
2. **Build an app.** Type `create an inventory tracking system` and press
   **Build it**. The task list shows *Design the tables* and then one
   *Design screens for …* task per table, ticking off as workers finish.
3. **Review and approve.** When the app reaches *review*, check the
   proposed tables and press **Approve tables**. Only now are the tables
   created in PostgreSQL.
4. **Open the app.** Add suppliers and products, then edit, search and
   delete records through the generated list, detail and form screens.
5. **Change it.** Enter `add a reorder level field to products`. A new
   version is built, you approve the changed tables, and existing records
   are kept.
6. **No LLM needed:** on the dashboard, *Or import a hand-written spec →
   Load inventory example* loads `examples/inventory.json` directly.

> In the default **replay** mode, answers come from saved files in
> `fixtures/llm/`. Only the prompts above are recorded. Any other prompt
> fails with *"no saved answer for this prompt"*. To use your own prompts,
> switch to live or record mode (next section).

## 3. Choose the LLM mode

Set these in `.env`, then recreate the workers:

```bash
docker compose up -d --scale worker=3 worker
```

| `LLM_MODE` | What it does | Needs |
|---|---|---|
| `replay` (default) | Answers from `fixtures/llm/`; never calls the API | nothing |
| `record` | Calls Claude and saves each answer to `fixtures/llm/` for later replay | `ANTHROPIC_API_KEY` |
| `live` | Calls Claude every time | `ANTHROPIC_API_KEY` |

Other settings:

- **`LLM_MODEL`:** the Claude model (default `claude-opus-5-5`).
- **`LLM_REPLAY_DELAY`:** seconds each replayed answer takes. Use it in the
  failure demo (section 5).

To refresh the replay answers from the hand-written spec instead of Claude,
run `python3 scripts/make_fixtures.py`.

## 4. Run the tests

With the Compose stack running:

```bash
python3 -m unittest discover tests                                                 # unit tests, no stack needed
python3 scripts/smoke_test.py                                                      # 31 end-to-end checks through the gateway
docker compose exec -T orchestrator   python - < tests/spec_store_race.py          # 8 concurrent writers, no lost versions
docker compose exec -T worker         python - < tests/locks_and_fencing.py        # leases, fencing tokens, idempotent saves
docker compose exec -T query-executor python - < tests/query_executor_security.py  # 23 attacks: gateway + inside PostgreSQL
```

Each test ends with `ok` or `all N checks passed`. The first failure stops
the test with a `FAILED: …` line.

## 5. Demos

### Follow one request through every process

```bash
python3 scripts/demo.py                          # or: python3 scripts/demo.py "your prompt"
```

The script walks through the whole flow and prints evidence from each
process:

- **Auth:** registering and logging in.
- **Workers:** tasks spread across the 3 workers.
- **One merged log:** a time-ordered trail across the orchestrator, the
  workers and the spec store, including the version conflicts.
- **Redis:** the consumer-group state.
- **Spec store:** every version and which worker wrote it.
- **PostgreSQL:** the tables created on approval.
- **Records:** written and read back through the query executor.

### Live failure demo for a presentation: a worker stops, another finishes, saved once

```bash
python3 scripts/worker_failover_live.py          # freeze a worker, take over, wake it up
python3 scripts/worker_failover_live.py --kill   # the worker crashes instead
```

Paced by the presenter: it waits for Enter before starting the build, before
freezing (or killing) the worker running *Design the tables*, and before
waking it again. It shows the worker's fencing token, a countdown since its
last check-in until another worker takes the task over at 30 s, the new
worker's higher token and its save, and, after `docker unpause`, the old
worker noticing it lost the task and stopping without saving. It ends by
reading the spec store's SQLite file: exactly one version per task. It
prints a login for the browser so the build can be shown there too. Add
`--auto` to run without pauses. About 2.5 minutes.

### Failure demo: kill a worker during a task

**One command:**

```bash
python3 scripts/failure_demo.py        # or: python3 scripts/failure_demo.py 60   (slower)
```

It slows the workers down, starts a build, stops the worker running the
*tables* task, waits for another worker to take over, checks there are no
duplicate versions, then puts the workers back to normal. It takes about
2 minutes and ends with a summary box.

**By hand**, to show each step yourself:

1. **Slow the replies down** so there is time to act:
   ```bash
   LLM_REPLAY_DELAY=20 docker compose up -d --scale worker=3 worker
   ```
2. **Start a build in the browser.** While *Design the tables* says
   *running*, find the worker running it:
   ```bash
   docker compose logs worker | grep "running tables"   # the log prefix names the container
   docker stop -t 0 final-project-worker-<n>
   ```
3. **Watch another worker take over:**
   ```bash
   docker compose logs -f worker | grep -E "claimed|taking over"
   ```
   About 30 s after the stop, another worker logs
   `taking over from <id> (attempt 2)`. The build then finishes normally,
   with no duplicate versions.
4. **Put things back:**
   ```bash
   docker compose up -d --scale worker=3 worker
   ```

### Replication demo: kill the spec-store main while it is saving

```bash
python3 scripts/spec_store_failover.py
```

A writer saves a new spec version about every 0.1 s. The script kills the
main with `docker kill`; within about 7 s the backup takes over with a
higher epoch and the writer carries on by itself. It then restarts the old
main (it comes back as backup and resyncs), kills the new main, and checks
that every confirmed version is on both nodes, numbered 1..N with no gaps or
duplicates. About 1.5 minutes.

### Replication demo: lose the PostgreSQL primary

```bash
python3 scripts/postgres_failover.py           # then, to put things back:
python3 scripts/postgres_failover.py --reset
```

It creates an app with 20 records, shows the same rows on the read-only
replica, kills the primary, promotes the replica, and then logs in, reads
the 20 records and writes a new one through the website, without
restarting any service. `--reset` brings the old primary back and clones a
fresh replica from it (writes made after the promotion are discarded).
**Always run `--reset` before starting the old primary any other way**:
two promoted servers would both accept writes.

## 6. Run on Kubernetes (minikube)

**Stop Compose first**, since both use port 8080 and a lot of memory:
`docker compose stop`.

```bash
cp .env.example .env                    # if not done already; becomes Secret "appbuilder-env"
minikube start -p appbuilder --nodes 3 --cpus 2 --memory 2200m --cni=calico
MINIKUBE_PROFILE=appbuilder k8s/deploy.sh   # builds images, loads them into every node, applies k8s/, waits
kubectl -n appbuilder port-forward svc/web 8080:80
```

- **Nodes:** 3 nodes fit in 8 GB of Docker memory. With more memory, use
  `--nodes 4` as in the proposal. Anti-affinity puts the spec-store main and
  backup, and the PostgreSQL primary and replica, on different nodes.
- **Calico:** `--cni=calico` makes Kubernetes enforce
  `k8s/network-policy.yaml`. Without it the policies are ignored.
- **Metrics server:** `deploy.sh` enables it for the worker autoscaler
  (`kubectl -n appbuilder get hpa`).
- **The port-forward** keeps running, so leave that terminal open.

Open **http://localhost:8080** and use the app as in section 2. Then, in
another terminal:

```bash
kubectl -n appbuilder get pods -o wide        # 2 replicas of each stateless service, 3 workers
python3 scripts/smoke_test.py                 # same 31 checks
kubectl -n appbuilder exec -i deploy/orchestrator -- python - < tests/spec_store_race.py
kubectl -n appbuilder logs -f statefulset/worker --all-containers
```

Notes:

- **After changing code,** rerun `k8s/deploy.sh`.
- **Fixtures:** the workers read replay fixtures from a ConfigMap. Record
  new answers with Compose (`LLM_MODE=record`), then rerun `k8s/deploy.sh`.
- **Kill a worker pod:** `kubectl -n appbuilder delete pod worker-1`.
  Kubernetes restarts it under the same name, and it resumes its own
  pending tasks.
- **Kill the spec-store main:** find it with
  `kubectl -n appbuilder logs spec-store-0 | grep MAIN` (or `spec-store-1`),
  then `kubectl -n appbuilder delete pod <it> --grace-period=0 --force`. The
  other pod logs `now the MAIN spec store (epoch N)` within about 7 s.
- **Lose a node:** `minikube -p appbuilder node stop appbuilder-m02`. Pods on it
  stop; the copies on the other nodes keep the platform running.

## 7. Front-end development mode (optional)

To change the React UI with hot reload while the back end runs in Compose:

```bash
cd web
npm install
npm run dev          # http://localhost:5173; /api is proxied to localhost:8080
```

## 8. Stop and reset

```bash
docker compose stop              # stop; keeps all data
docker compose down              # remove containers; keeps data volumes
docker compose down -v           # removes ALL data: users, apps, records, task queue
minikube stop -p appbuilder      # Kubernetes: stop the cluster (keeps data)
minikube delete -p appbuilder    # Kubernetes: delete everything
```

## 9. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `port is already allocated` on 8080 | Something else uses 8080. Often the other deployment: `docker compose stop` or stop the `kubectl port-forward` |
| query-executor exits with *"executor_svc needs CREATEROLE"* | The database volume predates per-app roles. Run `docker compose exec postgres psql -U postgres -d appbuilder -c "ALTER ROLE executor_svc CREATEROLE"`, then `docker compose up -d query-executor` |
| postgres-replica logs *"password authentication failed for user replicator"* and retries | The database volume predates the replica. Create the role: `docker compose exec postgres psql -U postgres -d appbuilder -c "CREATE ROLE replicator REPLICATION LOGIN PASSWORD '<REPLICATION_DB_PASSWORD from .env>'"` |
| Neither spec-store node becomes main (both log nothing after "starting as backup") | Only a node with every confirmed write may become main. If the node that has them is gone for good, see "Recovering the spec store by hand" in [docs/design.md](docs/design.md) |
| Build fails with *"no saved answer for this … prompt"* | Replay mode only knows recorded prompts. Use one from section 2, or set `LLM_MODE=record` with an API key |
| App stuck in *building* | `docker compose logs worker orchestrator`. Make sure the workers are running: `docker compose ps worker` |
| Suddenly sent back to the login page | The token expired (12 h) or `JWT_SECRET` changed and services restarted. Log in again |
| Services restart in a loop after editing `.env` | Passwords in `.env` must match the ones the database was created with. Change them back, or `docker compose down -v` to start fresh (deletes data) |
| minikube pods `Pending` or `OOMKilled` | Not enough memory. Raise Docker Desktop's memory or `minikube start --memory=…` |
| Logs for one service | `docker compose logs -f <service>` (auth, orchestrator, worker, spec-store-1, spec-store-2, query-executor, web, postgres, postgres-replica, redis) |
