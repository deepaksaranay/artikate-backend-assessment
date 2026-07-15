from django.db import models

from .context import get_current_tenant_id


class Tenant(models.Model):
    name = models.CharField(max_length=255)
    subdomain = models.SlugField(unique=True)

    def __str__(self):
        return self.name


class NoTenantInContextError(Exception):
    """
    Raised when tenant-scoped code runs with no tenant set in context.

    Deliberately fails LOUD rather than silently returning an unfiltered
    (all-tenant) queryset. A missing tenant context is a bug in whatever
    called this code (middleware didn't run, or a background job forgot
    to set tenant context) — returning all tenants' data in that case
    would be exactly the data leak this whole section exists to prevent.
    """


class TenantManager(models.Manager):
    """
    Automatically scopes every queryset to the tenant currently set in
    context (via middleware, or `tenant_context(...)` for non-request
    code such as management commands or Celery tasks).

    This cannot be bypassed by `Order.objects.all()` because `.all()`
    calls `get_queryset()` internally — there is no code path to a
    queryset on this manager that skips `get_queryset()`. The escape
    hatch for legitimate cross-tenant needs (e.g. a superadmin dashboard)
    is the separate `Order.all_tenants` manager below, which makes the
    bypass explicit and greppable in code review, rather than something
    a developer can do accidentally.
    """

    def get_queryset(self):
        tenant_id = get_current_tenant_id()
        if tenant_id is None:
            raise NoTenantInContextError(
                "No tenant set in context. Did TenantMiddleware run for this "
                "request, or (for background jobs) did you wrap this code in "
                "`with tenant_context(tenant_id): ...`?"
            )
        return super().get_queryset().filter(tenant_id=tenant_id)


class UnscopedManager(models.Manager):
    """Explicit, intentionally-named escape hatch — bypasses tenant scoping."""

    def get_queryset(self):
        return super().get_queryset()


class Order(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    reference = models.CharField(max_length=64)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    objects = TenantManager()          # default manager: always scoped
    all_tenants = UnscopedManager()    # explicit escape hatch, used sparingly

    def __str__(self):
        return f"Order {self.reference} (tenant={self.tenant_id})"
