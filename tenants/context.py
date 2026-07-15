"""
Section 3: tenant context storage.

Deliberately implemented with `contextvars.ContextVar`, not a plain
thread-local (`threading.local`). See ANSWERS.md for the full reasoning;
short version: thread-locals are keyed per OS thread, but Django's async
views/ASGI workers can run many concurrent requests as separate asyncio
Tasks on the SAME thread (an event loop). A thread-local would leak one
request's tenant into another concurrent request on that thread.
`contextvars.ContextVar` is copied per-Task by asyncio, so each request's
context is isolated even when they share a thread — and it works
identically, with no code change, in sync (WSGI) Django too.
"""
import contextvars

_current_tenant_id: contextvars.ContextVar = contextvars.ContextVar(
    "current_tenant_id", default=None
)


def set_current_tenant_id(tenant_id):
    return _current_tenant_id.set(tenant_id)


def get_current_tenant_id():
    return _current_tenant_id.get()


def reset_current_tenant_id(token):
    _current_tenant_id.reset(token)


class tenant_context:
    """Context manager: `with tenant_context(tenant_id): ...`. Used by
    middleware and directly in tests / management commands / Celery
    tasks that need to run tenant-scoped code outside of a request."""

    def __init__(self, tenant_id):
        self.tenant_id = tenant_id
        self._token = None

    def __enter__(self):
        self._token = set_current_tenant_id(self.tenant_id)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        reset_current_tenant_id(self._token)
