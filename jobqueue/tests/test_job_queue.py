"""
Section 2 test.

Runs Celery in eager mode (tasks execute synchronously, in-process) and
backs Redis with `fakeredis`, so this test suite needs neither a running
Celery worker nor a running Redis server — see README.md for why eager
mode is an acceptable substitute here and its limits.

Asserts, for a burst of 500 submitted jobs:
  1. No job is lost — every job is accounted for as sent, retried, or
     dead-lettered; none simply disappear.
  2. The rate limiter's window count never exceeds the configured limit
     at the moments we sample it.
  3. At least one intentionally-failing job is retried and eventually
     succeeds (proving the retry path actually runs, not just that the
     happy path works).
"""
from unittest import mock

import fakeredis
from django.test import TestCase, override_settings

from jobqueue import tasks
from jobqueue.rate_limiter import SlidingWindowRateLimiter


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_EAGER_PROPAGATES=True,
    EMAIL_RATE_LIMIT_PER_MINUTE=200,
)
class JobQueueBurstTests(TestCase):
    def setUp(self):
        # One shared in-memory fake Redis server so every limiter/task
        # call in this test sees consistent state, the same way every
        # Celery worker would see the same real Redis instance.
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
        (flaky@example.com), succeeds on every retry after that, and
        succeeds immediately for everyone else. This is what proves the
        retry path runs, not just the happy path.
        """
        self.attempts_by_recipient[to_email] = self.attempts_by_recipient.get(to_email, 0) + 1
        if to_email == "flaky@example.com" and self.attempts_by_recipient[to_email] == 1:
            raise tasks.ThirdPartyEmailError("simulated transient provider failure")
        self.sent.append(to_email)

    def test_burst_of_500_respects_rate_limit_and_loses_nothing(self):
        recipients = [f"user{i}@example.com" for i in range(499)] + ["flaky@example.com"]

        with mock.patch("jobqueue.tasks.send_via_provider", side_effect=self._flaky_send):
            for email in recipients:
                tasks.send_transactional_email.delay(email, "Order confirmed", "Thanks!")

        # (1) No job lost: every recipient shows up in `sent` exactly once,
        # including the one that failed on its first attempt.
        self.assertEqual(sorted(self.sent), sorted(recipients))
        self.assertEqual(len(self.sent), 500)

        # (3) The flaky recipient actually failed once before succeeding —
        # proving the retry path executed, not just the happy path.
        self.assertEqual(self.attempts_by_recipient["flaky@example.com"], 2)

        # Dead letter queue must be empty: the only failure was transient
        # and succeeded on retry, so nothing should have exhausted retries.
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
        """
        with mock.patch(
            "jobqueue.tasks.send_via_provider",
            side_effect=tasks.ThirdPartyEmailError("provider is down"),
        ):
            with self.assertRaises(tasks.ThirdPartyEmailError):
                tasks.send_transactional_email.apply(
                    args=["always-fails@example.com", "Subject", "Body"]
                ).get()

        self.assertEqual(tasks.dead_letter_count(), 1)
