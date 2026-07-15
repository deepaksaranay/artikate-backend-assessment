"""
Section 2: Redis-backed sliding-window rate limiter.

Chosen approach: sliding window via a Redis sorted set (ZSET), atomic via
a single Lua script (EVALSHA/EVAL) so the "check + record" sequence can
never race across concurrent Celery workers. See DESIGN.md for why this
was chosen over a token bucket or fixed window.
"""
import time
import uuid

import redis
from django.conf import settings

# Lua script executed atomically on the Redis server. Redis guarantees a
# Lua script runs to completion without interleaving with any other
# command, so this whole "prune old entries, count, maybe add" sequence
# is race-free even under heavy concurrent CALLs from many workers.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

-- Drop entries older than the window.
redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)

local count = redis.call('ZCARD', key)

if count < limit then
    redis.call('ZADD', key, now_ms, member)
    -- Expire the whole key a little after the window closes so an idle
    -- key doesn't live in Redis forever.
    redis.call('PEXPIRE', key, window_ms + 1000)
    return 1
else
    return 0
end
"""


class RateLimitExceeded(Exception):
    """Raised when the caller explicitly asks to fail loudly instead of polling."""


class SlidingWindowRateLimiter:
    """
    Sliding-window rate limiter: "no more than `limit` events in any
    trailing `window_seconds` window."

    Redis command used: ZADD / ZREMRANGEBYSCORE / ZCARD, wrapped in a
    single EVAL call so they execute atomically as one unit.
    """

    def __init__(self, redis_client=None, key="email:rate_limit", limit=None, window_seconds=60):
        self.redis = redis_client or redis.from_url(settings.REDIS_URL)
        self.key = key
        self.limit = limit or settings.EMAIL_RATE_LIMIT_PER_MINUTE
        self.window_ms = window_seconds * 1000
        self._script = self.redis.register_script(_SLIDING_WINDOW_LUA)

    def try_acquire(self) -> bool:
        """
        Attempt to consume one slot. Returns True if allowed, False if the
        window is currently full. Does NOT block or sleep — the caller
        (a Celery task) decides what to do with a False result, typically
        by retrying with Celery's own countdown/backoff rather than
        time.sleep(), which would tie up a worker process.
        """
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}:{uuid.uuid4().hex}"  # unique per attempt, required by ZADD
        allowed = self._script(
            keys=[self.key],
            args=[now_ms, self.window_ms, self.limit, member],
        )
        return bool(allowed)

    def current_count(self) -> int:
        now_ms = int(time.time() * 1000)
        self.redis.zremrangebyscore(self.key, "-inf", now_ms - self.window_ms)
        return self.redis.zcard(self.key)


def get_rate_limiter() -> SlidingWindowRateLimiter:
    return SlidingWindowRateLimiter(
        window_seconds=getattr(settings, "EMAIL_RATE_LIMIT_WINDOW_SECONDS", 60)
    )
