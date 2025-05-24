# Distributed Job Queue — FastAPI Edition

A Python remake of the original Express/React prototype, now powered by FastAPI and Uvicorn. It keeps the same queue behavior and REST API while serving the dashboard directly from the API process.

## What it includes

- Durable SQLite job storage
- Atomic polling and job leases
- Acknowledgement on successful processing
- Automatic retries and a dead-letter queue (`DLQ`)
- Per-user submission limits and running-job quotas
- Idempotent job submission
- Bearer API-key authentication
- FastAPI request validation and automatic OpenAPI documentation
- Live dashboard polling, metrics, job submission, and detail inspection
- Expired-lease recovery when a worker disappears
- Tests built with `unittest` and FastAPI's `TestClient`

## Architecture

```text
Browser dashboard ── REST ──> FastAPI / Uvicorn ──> SQLite
                                                     ▲
                                                     │ poll / lease / ack
                                                     │
                                                Python worker(s)
```

## Run it

Python 3.11 or newer is required. Install the project and test dependencies first:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
```

Then open two terminals from this directory.

Terminal 1 — API and dashboard:

```bash
python3 run_server.py
```

Terminal 2 — worker:

```bash
python3 run_worker.py
```

Open [http://localhost:4000](http://localhost:4000). Both commands use `queue.db` in the current directory by default.

FastAPI's interactive API documentation is available at
[http://localhost:4000/docs](http://localhost:4000/docs), with the OpenAPI schema at
[http://localhost:4000/openapi.json](http://localhost:4000/openapi.json).

The worker intentionally simulates 1–3 seconds of work and a 30% failure rate, matching the original prototype. Failed jobs are retried up to three times before moving to the DLQ.

You may run more worker processes to demonstrate distributed job claiming:

```bash
python3 run_worker.py --worker-id worker-a
python3 run_worker.py --worker-id worker-b
```

## REST API

The dashboard uses the prototype key `user-1-key`. API requests use:

```text
Authorization: Bearer user-1-key
```

| Method | Route | Description |
| --- | --- | --- |
| `GET` | `/health` | Public health check |
| `GET` | `/jobs?status=PENDING&limit=50` | List the authenticated user's jobs |
| `GET` | `/jobs/{job_id}` | Inspect one job |
| `POST` | `/jobs` | Submit `{ "payload": ... }` |
| `GET` | `/metrics` | Get the user's queue counters |

Example submission:

```bash
curl -X POST http://localhost:4000/jobs \
  -H 'Authorization: Bearer user-1-key' \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: example-001' \
  -d '{"payload":{"value":"demo text"}}'
```

Submitting the same idempotency key for the same user returns the original job instead of inserting a duplicate.

## Configuration

The server and worker can share a custom database using `--db`:

```bash
python3 run_server.py --host 0.0.0.0 --port 8080 --db ./data/queue.db
python3 run_worker.py --db ./data/queue.db
```

The defaults can also be set with:

- `JOB_PROCESSOR_HOST`
- `JOB_PROCESSOR_PORT`
- `JOB_PROCESSOR_DB`

Prototype users, limits, lease duration, and polling interval live in `job_processor/config.py`.

## Add real job processing

Replace `Worker.simulated_processor` in `job_processor/worker.py`, or inject a processor when embedding the worker:

```python
from job_processor import Config, JobStore
from job_processor.worker import Worker

config = Config()
store = JobStore(config.database_path, config)

def process(job):
    print(job["payload"])

Worker(store, config, processor=process).run_forever()
```

## Test it

```bash
python3 -m unittest discover -v
```

The suite covers FastAPI validation and OpenAPI generation, authentication, submission, listing, details, metrics, idempotency, user isolation, successful acknowledgement, retries/DLQ, and expired-lease recovery.

## Prototype trade-offs

SQLite and polling keep local setup simple, but SQLite's write concurrency and polling latency make this unsuitable for high-throughput production workloads. A production version would normally use a managed queue or broker, stronger authentication, structured telemetry, retry backoff, and worker autoscaling.
