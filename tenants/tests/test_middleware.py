from django.http import HttpResponse
from django.test import RequestFactory, TestCase

from tenants.context import get_current_tenant_id
from tenants.middleware import TenantMiddleware
from tenants.models import Tenant


class TenantMiddlewareTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(name="Acme", subdomain="acme")

    def setUp(self):
        self.factory = RequestFactory()

    def test_resolves_tenant_from_header_and_cleans_up_after(self):
        seen_tenant_id = {}

        def get_response(request):
            seen_tenant_id["value"] = get_current_tenant_id()
            return HttpResponse("ok")

        middleware = TenantMiddleware(get_response)
        request = self.factory.get("/", HTTP_X_TENANT_ID=str(self.tenant.id))
        response = middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen_tenant_id["value"], self.tenant.id)
        # Context must be cleared once the middleware returns.
        self.assertIsNone(get_current_tenant_id())

    def test_unknown_tenant_returns_400_not_a_500_or_silent_passthrough(self):
        middleware = TenantMiddleware(lambda request: HttpResponse("should not reach here"))
        request = self.factory.get("/", HTTP_X_TENANT_ID="999999")
        response = middleware(request)
        self.assertEqual(response.status_code, 400)

    def test_context_cleaned_up_even_if_view_raises(self):
        def get_response(request):
            raise ValueError("boom")

        middleware = TenantMiddleware(get_response)
        request = self.factory.get("/", HTTP_X_TENANT_ID=str(self.tenant.id))
        with self.assertRaises(ValueError):
            middleware(request)
        # Even though the view blew up, the finally block must have reset context.
        self.assertIsNone(get_current_tenant_id())
