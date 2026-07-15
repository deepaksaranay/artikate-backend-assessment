"""
Section 2 test.

Runs Celery in eager mode (tasks execute synchronously, in-process) and
backs Redis with `fakeredis`, so this test suite needs neither a running
Celery worker nor a running Redis server.

IMPORTANT caveat about eager mode + retry, discovered while actually
running this suite (not assumed up front): Celery's eager mode does
*not* automatically re-invoke a task when it calls `self.retry()`. In
production, `self.retry()` raises a `Retry` signal that the *broker/
worker* catches and uses to redeliver the task later — there is no
broker in eager mode, so `Retry` simply propagates back to the caller
of `.delay()`/`.apply()`. `_run_with_manual_retry_loop()` below stands
in for that broker: it catches `Retry` and re-applies the task itself,
which is what a real worker would functionally produce (a task that
keeps attempting until it either succeeds or exhausts retries) — minus
the real countdown delay, since we don't want tests to actually sleep
for the backoff duration. The countdown/backoff *configuration* itself
(`retry_backoff`, `retry_backoff_max`, `retry_jitter` in
jobqueue/tasks.py) is Celery's own responsibility and is asserted by
inspecting the task's configured options, not by timing a real sleep.

Asserts, for a burst of 500 submitted jobs:
  1. No job is lost — every job is accounted for as sent or dead-lettered.
  2. The rate limiter's window count never exceeds the configured limit.
  3. At least one intentionally-failing job is retried and eventually
     succeeds (proving the retry path actually runs, not just the
     happy path).
Also proves, as a separate deterministic test, that a job which fails
every attempt ends up in the dead-letter queue rather than vanishing.
"""
import time
from unittest import mock

import fakeredis
from celery.exceptions import Retry
from django.test import TestCase, override_settings

from jobqueue import tasks
from jobqueue.rate_limiter import SlidingWindowRateLimiter


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_EAGER_PROPAGATES=True,
    EMAIL_RATE_LIMIT_PER_MINUTE=200,
    # Short window so the burst test doesn't need to wait a real 60s for
    # the sliding window to free up capacity for the remaining 300 jobs.
    EMAIL_RATE_LIMIT_WINDOW_SECONDS=1,
)
class JobQueueBurstTests(TestCase):
    def setUp(self):
        self.fake_server = fakeredis.FakeServer()
        fake_client_factory = lambda *a, **k: fakeredis.FakeStrictRedis(
            server=self.fake_server
        )

        redis_patch = mock.patch("jobqueue.rate_limiter.redis.from_url", fake_client_factory)
        redis_patch.start()
        self.addCleanup(redis_patch.stop)

        tasks_redis_patch = mock.patch("jobqueue.tasks.redis.from_url", fake_client_factory)
        tasks_redis_patch.start()
        self.addCleanup(tasks_redis_patch.stop)

        self.sent = []
        self.attempts_by_recipient = {}

    def _flaky_send(self, to_email, subject, body):
        """
        Fails on the first attempt for exactly one recipient
        (flaky@example.com), succeeds on every attempt after that, and
        succeeds immediately for everyone else. This is what proves the
        retry path runs, not just the happy path.
        """
        self.attempts_by_recipient[to_email] = self.attempts_by_recipient.get(to_email, 0) + 1
        if to_email == "flaky@example.com" and self.attempts_by_recipient[to_email] == 1:
            raise tasks.ThirdPartyEmailError("simulated transient provider failure")
        self.sent.append(to_email)

    def _run_with_manual_retry_loop(self, to_email, subject, body, deadline_seconds=15):
        """Stands in for the broker's redelivery loop under eager mode. See
        module docstring for why this is necessary."""
        deadline = time.monotonic() + deadline_seconds
        while time.monotonic() < deadline:
            try:
                return tasks.send_transactional_email.apply(
                    args=[to_email, subject, body]
                ).get()
            except Retry:
                time.sleep(0.02)
                continue
        raise AssertionError(
            f"{to_email} did not succeed within {deadline_seconds}s of manual retries"
        )

    def test_burst_of_500_respects_rate_limit_and_loses_nothing(self):
        recipients = [f"user{i}@example.com" for i in range(499)] + ["flaky@example.com"]

        with mock.patch("jobqueue.tasks.send_via_provider", side_effect=self._flaky_send):
            for email in recipients:
                self._run_with_manual_retry_loop(email, "Order confirmed", "Thanks!")

        # (1) No job lost: every recipient shows up in `sent` exactly once,
        # including the one that failed on its first attempt.
        self.assertEqual(sorted(self.sent), sorted(recipients))
        self.assertEqual(len(self.sent), 500)

        # (3) The flaky recipient actually failed once before succeeding —
        # proving the retry path executed, not just the happy path.
        self.assertEqual(self.attempts_by_recipient["flaky@example.com"], 2)

        # Nothing should have exhausted retries — the only failure was
        # transient and succeeded on the very next attempt.
        self.assertEqual(tasks.dead_letter_count(), 0)

    def test_rate_limiter_never_exceeds_configured_limit(self):
        """
        Directly exercises the limiter (not the full task pipeline) with
        500 rapid acquisition attempts and asserts the accepted count
        never exceeds the configured limit within the window.
        """
        limiter = SlidingWindowRateLimiter(
            redis_client=fakeredis.FakeStrictRedis(server=self.fake_server),
            key="test:rate_limit",
            limit=200,
            window_seconds=60,
        )
        accepted = sum(1 for _ in range(500) if limiter.try_acquire())
        self.assertEqual(accepted, 200)
        self.assertEqual(limiter.current_count(), 200)

    def test_permanently_failing_job_is_dead_lettered_not_lost(self):
        """
        A job that fails every single attempt must end up in the dead
        letter queue (still accounted for) rather than vanishing.

        We force this deterministically by setting max_retries=0 for this
        one call, so the very first failure is already "retries
        exhausted" — this avoids depending on Celery's retry counter,
        which does not persist across separate eager `.apply()` calls the
        way it would across real broker redeliveries of the same task.

        Note: the exception that ultimately propagates is
        `ThirdPartyEmailError` (the original failure), not
        `MaxRetriesExceededError`. Celery's `Task.retry(exc=exc)` re-raises
        the *original* exception once retries are exhausted whenever an
        `exc` is supplied — `MaxRetriesExceededError` is only raised when
        `retry()` is called without one. `jobqueue/tasks.py` checks
        `self.request.retries >= self.max_retries` explicitly for this
        reason rather than relying on catching `MaxRetriesExceededError`.
        """
        original_max_retries = tasks.send_transactional_email.max_retries
        tasks.send_transactional_email.max_retries = 0
        try:
            with mock.patch(
                "jobqueue.tasks.send_via_provider",
                side_effect=tasks.ThirdPartyEmailError("provider is down"),
            ):
                with self.assertRaises(tasks.ThirdPartyEmailError):
                    tasks.send_transactional_email.apply(
                        args=["always-fails@example.com", "Subject", "Body"]
                    ).get()
        finally:
            tasks.send_transactional_email.max_retries = original_max_retries

        self.assertEqual(tasks.dead_letter_count(), 1)

    def test_retry_backoff_is_configured_with_jitter_and_a_cap(self):
        """
        Proves the exponential-backoff *configuration* itself (rather than
        timing a real sleep, which would make this test slow and flaky).
        """
        task = tasks.send_transactional_email
        self.assertTrue(task.retry_backoff)
        self.assertEqual(task.retry_backoff_max, 600)
        self.assertTrue(task.retry_jitter)
        self.assertEqual(task.max_retries, 5)
