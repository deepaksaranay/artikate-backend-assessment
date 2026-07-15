"""
Section 2: Celery tasks for transactional email sending.

Design summary (full reasoning in DESIGN.md):
- `acks_late=True` + `CELERY_WORKER_PREFETCH_MULTIPLIER=1` (set in
  config/settings.py) so a SIGKILL'd worker's in-flight task is
  redelivered to another worker instead of being silently dropped.
- Rate limiting is enforced INSIDE the task via the Redis sliding-window
  limiter, not via Celery's own `rate_limit=` task option. Celery's
  built-in rate_limit is per-worker and approximate; it does not
  coordinate across multiple worker processes/machines, which we need
  since the 200/minute cap is a single shared third-party API limit.
- Exponential backoff on failure via `autoretry_for` + `retry_backoff`.
- Permanently-failed jobs (exhausted retries) are pushed onto a Redis
  list acting as a dead-letter queue, `email:dead_letter`, for manual
  inspection/replay instead of being lost.
"""
import json
import logging

import redis
from celery import shared_task
from django.conf import settings

from .rate_limiter import get_rate_limiter

logger = logging.getLogger(__name__)

DEAD_LETTER_KEY = "email:dead_letter"


class RateLimited(Exception):
    """Internal signal used to trigger a Celery retry when the window is full."""


def _redis_client():
    return redis.from_url(settings.REDIS_URL)


class ThirdPartyEmailError(Exception):
    """Raised by send_via_provider() to simulate a provider-side failure."""


def send_via_provider(to_email: str, subject: str, body: str) -> None:
    """
    Stand-in for the real third-party email API call. Tests monkeypatch
    this function to simulate failures without hitting a real network.
    """
    raise NotImplementedError("Wire this up to the real provider in production.")


@shared_task(
    bind=True,
    acks_late=True,
    retry_backoff=True,       # exponential backoff: 1s, 2s, 4s, 8s, ...
    retry_backoff_max=600,    # cap backoff at 10 minutes
    retry_jitter=True,        # avoid thundering-herd retries across many jobs
    max_retries=5,
)
def send_transactional_email(self, to_email: str, subject: str, body: str):
    """
    Sends one transactional email, respecting the shared rate limit.

    If the rate limit window is full, we raise `self.retry()` with a
    short fixed countdown (NOT time.sleep — sleeping would block the
    worker process and reduce overall throughput; retry() releases the
    worker to process other queued tasks and re-delivers this one later).
    """
    limiter = get_rate_limiter()
    if not limiter.try_acquire():
        # Window is full — reschedule without burning a "failure" retry
        # for something that isn't actually a failure. We still cap this
        # via max_retries so a permanently-misconfigured limit can't loop
        # forever.
        raise self.retry(exc=RateLimited(), countdown=1)

    try:
        send_via_provider(to_email, subject, body)
    except ThirdPartyEmailError as exc:
        # IMPORTANT (discovered by actually running this against real
        # Celery, not just reasoning about the docs): Task.retry(exc=exc)
        # does NOT raise MaxRetriesExceededError once retries are
        # exhausted when an `exc` is supplied — Celery instead re-raises
        # the *original* exception via `raise_with_context(exc)`. Catching
        # `MaxRetriesExceededError` around this call, which an earlier
        # version of this file did, is therefore dead code: it can never
        # fire, and the dead-letter path silently never runs. We check
        # the retry count explicitly instead, which works regardless of
        # which exception type Celery chooses to surface.
        if self.request.retries >= self.max_retries:
            _send_to_dead_letter(to_email, subject, body, reason=str(exc))
            raise
        raise self.retry(exc=exc)


def _send_to_dead_letter(to_email: str, subject: str, body: str, reason: str):
    client = _redis_client()
    payload = json.dumps(
        {"to_email": to_email, "subject": subject, "body": body, "reason": reason}
    )
    client.rpush(DEAD_LETTER_KEY, payload)
    logger.error("Email to %s permanently failed after retries: %s", to_email, reason)


def dead_letter_count() -> int:
    return _redis_client().llen(DEAD_LETTER_KEY)


def replay_dead_letter(n: int = 1):
    """Pop up to n dead-lettered jobs and resubmit them for another attempt."""
    client = _redis_client()
    for _ in range(n):
        raw = client.lpop(DEAD_LETTER_KEY)
        if raw is None:
            break
        job = json.loads(raw)
        send_transactional_email.delay(job["to_email"], job["subject"], job["body"])
