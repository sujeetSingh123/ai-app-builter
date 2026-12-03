LLM_MODE=replay

LLM_REPLAY_DELAY=30 docker compose up  --scale worker=3


Check that the 3 workers are up:
docker ps --filter name=worker --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'



Terminal 2
docker compose logs -f --since 0s worker | grep --line-buffered -E "running|locked|claimed|taking over|saved version|taken over|belongs to"


Terminal 3
docker pause final-project-worker-2
docker ps --filter name=worker --format 'table {{.Names}}\t{{.Status}}'

docker unpause final-project-worker-2



Step 6: show there's no duplicate. Browser: let the build finish, then scroll to Version history. You'll see v1–v4, one per task, with no repeats.


Crash version (instead of steps 3–5)

docker kill final-project-worker-2
docker ps -a --filter name=worker --format 'table {{.Names}}\t{{.Status}}'     # shows: Exited (137)
Wait about 30 s for the claimed and taking over lines in Terminal 2. Then bring the worker back:
docker compose up -d --scale worker=3 worker

---

After the demo

In Terminal 2, press Ctrl-C. Then in Terminal 1:
docker compose up -d --scale worker=3 worker      # back to normal speed, every worker running

Other log views (optional)

docker compose logs -f worker                     # full worker logs, unfiltered
docker logs -f final-project-worker-1             # one worker only
docker compose logs -f orchestrator               # task creation and completion
docker compose logs --since 5m | grep -i error    # recent errors



 docker compose logs -f --since 0s worker | grep --line-buffered -E "running|locked|claimed|taking over|saved version|taken over|belongs to"