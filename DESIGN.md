# DESIGN.md — Section 2: Rate-Limited Async Job Queue

## Problem restated
Send transactional emails through a third-party provider capped at
200/minute. Traffic arrives in bursts (2,000 requests in <10s during flash
sales). Jobs must survive a worker crash mid-run and failed sends must be
retried without being lost.

## Architecture choice: Celery + Redis

| Option | Verdict | Why |
|---|---|---|
| **Celery + Redis** (chosen) | ✅ | Mature retry/backoff primitives (`retry_backoff`, `retry_jitter`, explicit `self.retry()`), `acks_late` for crash safety, and Redis is already required for the rate limiter — no second infra dependency. |
| **Django Q / Django Q2** | ❌ | Simpler setup, but weaker retry semantics (no built-in exponential backoff with jitter) and a smaller ecosystem for monitoring (no Flower equivalent). For a system that must survive worker crashes with guaranteed retry behaviour, Celery's more battle-tested crash/redelivery model matters more than Django Q's lower setup cost. |
| **Custom (DB-backed queue, e.g. a `Job` model polled by a cron/loop)** | ❌ | Full control, but we'd be re-implementing broker semantics (visibility timeouts, redelivery, worker concurrency) that Celery+Redis already solve correctly. Justifiable only if we couldn't run a broker at all. Given Redis is already a hard requirement for the rate limiter, this trade-off doesn't pay for itself here. |

**Chosen: Celery + Redis.** Redis is required regardless (for the rate
limiter), so using it as the broker too avoids running a second message
broker (e.g. RabbitMQ) for no added benefit at this scale.

## Rate limiter: sliding window over token bucket or fixed window

```
# Option A: Token bucket   — Redis DECR + TTL
# Option B: Sliding window — Redis sorted set + ZREMRANGEBYSCORE   <- chosen
# Option C: Fixed window   — Redis INCR + EXPIRE
```

**1. Why sliding window over the others**

- **Fixed window (Option C)** is the simplest but has a well-known boundary
  bug: if 200 emails go out in the last second of minute N and another 200
  go out in the first second of minute N+1, the provider sees 400 emails
  in ~2 seconds even though each individual window "only" allowed 200.
  Given the scenario explicitly describes flash-sale bursts, this
  boundary case is exactly the failure mode we can't afford.
- **Token bucket (Option A)** would also work correctly and is
  arguably simpler operationally (just DECR a counter, refill on a
  timer), but refilling "smoothly" over time normally needs either a
  background refill process or computing elapsed-time-based refill on
  each check, which adds a second moving part to reason about
  (a scheduled refill job that itself must not be lost across a crash).
- **Sliding window (Option B)**, using a Redis sorted set keyed by
  timestamp, gives an exact, self-cleaning count of "how many requests
  happened in the last 60 real seconds," with no separate refill
  process and no boundary bug — old entries are pruned as part of the
  same atomic check.

**2. How atomicity is guaranteed**

The "prune old entries → count → maybe add" sequence is executed as a
single Lua script via `redis.register_script()` / `EVAL`
(`jobqueue/rate_limiter.py::_SLIDING_WINDOW_LUA`). Redis executes a Lua
script to completion without interleaving any other client's commands,
so two Celery workers calling `try_acquire()` at the same instant cannot
both observe "199 of 200 used" and both add themselves — the second
worker's script execution always sees the first worker's `ZADD` because
they cannot run concurrently. This is stronger than a
`WATCH`/`MULTI`/`EXEC` optimistic-lock approach, which would require a
retry loop on conflict; the Lua script needs none.

**3. Behaviour under Redis failure**

**Fails closed.** If `try_acquire()` raises a connection error, the task
lets that exception propagate and Celery's configured `retry_backoff`/
`max_retries` will retry the
task shortly rather than treating a Redis outage as "rate limit not
applicable, send anyway." Failing open would risk exceeding the
provider's 200/minute cap the moment Redis has a blip — and provider caps
are enforced by *them*, not us, so a burst over the limit risks the
account being throttled or suspended entirely, which is a worse outcome
than a delayed email. A delayed transactional email is recoverable; a
provider-side suspension is not.

## In-flight tasks and `SIGKILL`

If a Celery worker process is `SIGKILL`'d mid-task:

- With the default Celery setting (`acks_late=False`), the task is
  **acknowledged to the broker as soon as it's received**, before
  execution finishes. A SIGKILL mid-execution means the task is gone —
  Redis has already marked it delivered/consumed, and it is **lost**.
- This project sets **`task_acks_late = True`** (in `config/settings.py`,
  `CELERY_TASK_ACKS_LATE = True`) plus per-task `acks_late=True`. This
  moves the acknowledgment to *after* the task finishes successfully. If
  the worker is killed mid-task, the broker never receives the ack and
  the task is **redelivered** to another (or the same, once restarted)
  worker.
- `CELERY_WORKER_PREFETCH_MULTIPLIER = 1` is set alongside this
  deliberately: with the default prefetch multiplier (4), a worker may
  have several unacked tasks reserved locally; if it's killed, all of
  those are redelivered at once, which can cause a thundering herd of
  duplicate sends right when the flash-sale traffic is already high.
  Prefetch=1 means a worker only ever holds one task at a time, so a
  crash redelivers at most one in-flight task.
- `CELERY_TASK_REJECT_ON_WORKER_LOST = True` explicitly tells Celery to
  requeue a task if the worker process disappears (vs. crashes reported
  via exception), covering the SIGKILL case specifically, since SIGKILL
  cannot be caught/handled by the process itself.

**Trade-off this creates:** `acks_late=True` means a task that
*completes* the email send but crashes before Celery can record success
(e.g. killed in the few milliseconds between the provider API returning
200 and the task function returning) will be redelivered and the email
sent **twice**. This system does not currently de-duplicate on the
provider side (e.g. an idempotency key per job). For transactional email
(order confirmation, OTP), an occasional duplicate is an acceptable
trade-off against silently losing the email; if this were payment
capture instead of email, the same crash-safety story would need an
idempotency key at the provider call, not just `acks_late`.

## Dead-letter handling

Jobs that exhaust `max_retries` (5, with exponential backoff via
`retry_backoff=True`, capped at 10 minutes, with jitter to avoid
synchronized retry storms) are pushed as JSON onto a Redis list,
`email:dead_letter`, via `jobqueue/tasks.py::_send_to_dead_letter`,
rather than being dropped. `replay_dead_letter()` pops and resubmits them
once the underlying issue (e.g. a provider outage) is resolved. This is
intentionally simple (a Redis list, not a separate model/table) because
the scenario doesn't call for a dead-letter admin UI — just "does not
lose jobs."
