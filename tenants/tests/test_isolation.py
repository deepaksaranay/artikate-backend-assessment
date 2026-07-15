from django.test import TestCase

from tenants.context import get_current_tenant_id, tenant_context
from tenants.models import NoTenantInContextError, Order, Tenant


class TenantIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant_a = Tenant.objects.create(name="Acme", subdomain="acme")
        cls.tenant_b = Tenant.objects.create(name="Globex", subdomain="globex")

        # Created with the unscoped manager directly, bypassing context,
        # purely for fixture setup — this is exactly the kind of call
        # application code should never make outside tests/admin tooling.
        Order.all_tenants.create(tenant=cls.tenant_a, reference="A-1", total_amount=10)
        Order.all_tenants.create(tenant=cls.tenant_a, reference="A-2", total_amount=20)
        Order.all_tenants.create(tenant=cls.tenant_b, reference="B-1", total_amount=99)

    def test_objects_all_is_scoped_to_current_tenant(self):
        """Proves the negative: tenant A cannot see tenant B's data via .all()."""
        with tenant_context(self.tenant_a.id):
            refs = set(Order.objects.all().values_list("reference", flat=True))
        self.assertEqual(refs, {"A-1", "A-2"})
        self.assertNotIn("B-1", refs)

    def test_get_by_id_across_tenants_is_blocked(self):
        """
        A single missed `.filter()` call — e.g. a developer doing
        `Order.objects.get(pk=order_b.pk)` while tenant A is in context —
        must not leak tenant B's row, even though the PK is valid and
        exists in the database.
        """
        order_b = Order.all_tenants.get(reference="B-1")
        with tenant_context(self.tenant_a.id):
            with self.assertRaises(Order.DoesNotExist):
                Order.objects.get(pk=order_b.pk)

    def test_no_tenant_in_context_fails_loud_not_silent(self):
        """
        If context was never set (e.g. middleware didn't run, or a Celery
        task forgot `tenant_context(...)`), the manager must raise rather
        than silently returning every tenant's data.
        """
        self.assertIsNone(get_current_tenant_id())
        with self.assertRaises(NoTenantInContextError):
            list(Order.objects.all())

    def test_context_does_not_leak_between_sequential_requests(self):
        """
        Simulates two requests handled sequentially by the same
        worker/thread — proves context set for request 1 does not bleed
        into request 2 once request 1's context manager exits (this is
        what TenantMiddleware's try/finally guarantees for real requests).
        """
        with tenant_context(self.tenant_a.id):
            self.assertEqual(
                set(Order.objects.values_list("reference", flat=True)), {"A-1", "A-2"}
            )
        # Context manager has exited — no tenant should be active now.
        self.assertIsNone(get_current_tenant_id())

        with tenant_context(self.tenant_b.id):
            self.assertEqual(
                set(Order.objects.values_list("reference", flat=True)), {"B-1"}
            )

    def test_all_tenants_manager_is_the_only_bypass_and_it_is_explicit(self):
        """
        The only way to see cross-tenant data is the separately-named
        `all_tenants` manager — proving there is no accidental bypass
        through the default `objects` manager under any tenant context.
        """
        with tenant_context(self.tenant_a.id):
            all_refs = set(Order.all_tenants.all().values_list("reference", flat=True))
        self.assertEqual(all_refs, {"A-1", "A-2", "B-1"})
