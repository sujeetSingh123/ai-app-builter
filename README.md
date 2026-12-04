##AI-Built App Builder

#### Steps to run the applications

1. Clone the repositories
2. Create .env and copy environment variables from env.environment
4. Run the application from docker compose
```
 docker compose up  --scale worker=3
```


### Useful commands to view logs

View Worker Status
```
docker ps --filter name=worker --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'
```

View Live logs from of workers containers tasks status

```
docker compose logs -f --since 0s worker | grep --line-buffered -E "running|locked|claimed|taking over|saved version|taken over|belongs to"

```

Pause the docker container of worker

```
docker pause <worker-container-name>
```

Unpause the docker container of worker

```
docker unpause <worker-container-name>
```
