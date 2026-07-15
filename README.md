# Backend Developer Technical Assessment — Artikate Studio

Submission for the Backend Developer (Python / Django / Systems
Engineering) assessment. All four required sections are implemented;
see the map below for where each deliverable lives.

## Where everything is

| Section | Code | Written reasoning |
|---|---|---|
| 1 — Diagnose a Broken System | `orders/views.py`, `orders/serializers.py`, `orders/models.py`, `orders/management/commands/seed_orders.py`, test: `orders/tests/test_query_counts.py` | `docs/incident_log.md`, `docs/silk_before_after.md` |
| 2 — Rate-Limited Job Queue | `jobqueue/tasks.py`, `jobqueue/rate_limiter.py`, test: `jobqueue/tests/test_job_queue.py` | `DESIGN.md` |
| 3 — Multi-Tenant Isolation | `tenants/models.py`, `tenants/middleware.py`, `tenants/context.py`, tests: `tenants/tests/` | `ANSWERS.md` (async/contextvars question) |
| 4 — Written Architecture Review | — | `ANSWERS.md` (Questions A and C) |

## Requirements
- Python 3.11+
- Redis running locally on the default port (`redis://localhost:6379/0`) —
  **only needed to run the app for real or to run Section 2's tests
  without the `fakeredis` fallback.** The test suite itself does not
  require a running Redis server (see "Running tests" below).

## Setup (should take under 5 minutes)

```bash
git clone <this-repo>
cd <this-repo>
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

python manage.py makemigrations orders tenants
python manage.py migrate
```

## Running the app

```bash
python manage.py runserver
```

Seed data to reproduce the Section 1 regression:
```bash
python manage.py seed_orders --customer-id 1 --orders 200 --items-per-order 3
```

Then compare:
- `GET http://localhost:8000/api/orders/summary-broken/?customer_id=1` — the N+1 version
- `GET http://localhost:8000/api/orders/summary/?customer_id=1` — the fixed version

Open `http://localhost:8000/silk/requests/` to see per-request query
counts for both (django-silk).

To run the Section 2 queue for real (needs Redis + a Celery worker):
```bash
celery -A config worker --loglevel=info
```

## Running tests

```bash
python manage.py test
```
or, equivalently:
```bash
pytest
```

**If `pip install lupa` fails to build on your machine:** `lupa` (needed
so `fakeredis` can support the Lua script the rate limiter uses in
`jobqueue/tests/test_job_queue.py`) ships prebuilt wheels for common
platforms, so `pip install -r requirements.txt` should just work on
Windows/macOS/Linux with a recent Python. If it still fails to build in
your environment, the Section 2 tests are the only ones affected —
Sections 1 and 3 don't depend on it and will still pass.

**Note on Section 2's tests:** they run Celery in eager mode
(`CELERY_TASK_ALWAYS_EAGER=True`, set only inside the test via
`@override_settings`, not globally) and back Redis with `fakeredis`, so
the full suite runs without a live Redis server or a live Celery worker.
This is a deliberate scope trade-off: eager mode proves the retry,
dead-lettering, and rate-limiting *logic* is correct, but it does not
prove worker-crash/redelivery behaviour under a real broker — that part
(`acks_late`, `SIGKILL` handling) is verified by reasoning + Celery's
documented guarantees in `DESIGN.md`, not by an automated test, since
reliably simulating a `SIGKILL` mid-task in CI is its own significant
undertaking that felt out of scope for a 4–6 hour assessment. Section 1
and 3's tests run against the real Django ORM + SQLite, no mocking.

## Design decisions worth calling out up front

- **Section 1:** the fix is `select_related` + `prefetch_related` +
  swapping `obj.items.count()` for `len(obj.items.all())` in the
  serializer, since `.count()` bypasses the prefetch cache even when
  prefetching is otherwise correct. Full reasoning in `docs/incident_log.md`.
- **Section 2:** rate limiting is a Redis sorted-set sliding window,
  enforced via a single atomic Lua script — not `time.sleep()`, not
  Celery's built-in per-worker `rate_limit=`. Full reasoning in `DESIGN.md`.
- **Section 3:** tenant context uses `contextvars.ContextVar`, not
  `threading.local()`, specifically because of async-view failure modes.
  Full reasoning in `ANSWERS.md`.

## What I'd do next with more time
- Section 1: validate the same query-count fix against Postgres under
  real production data volumes — this was verified against SQLite
  locally, and SQLite's query planner/locking behaviour differs enough
  from Postgres that I wouldn't sign off on production numbers from this
  alone.
- Section 2: an integration test that actually starts a subprocess
  Celery worker and `SIGKILL`s it mid-task, to verify redelivery
  end-to-end rather than relying on Celery's documented `acks_late`
  behaviour.
- Section 3: a management command / decorator to make wrapping Celery
  tasks in `tenant_context(...)` less error-prone (e.g. a
  `@tenant_scoped_task` decorator that reads a `tenant_id` kwarg
  automatically) instead of requiring each task author to remember it.

## Optional Section 5 (screen recording)
Not included in this submission.
