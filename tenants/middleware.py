"""
Section 3: middleware that resolves the current tenant per request.

Resolution order:
  1. `X-Tenant-ID` / JWT-derived header (`request.META["HTTP_X_TENANT_ID"]`)
     — used by the mobile app / API clients that carry a signed JWT with
     a `tenant_id` claim already extracted upstream (auth middleware).
  2. Subdomain (`acme.ourapp.com` -> tenant.subdomain == "acme") — used by
     browser-based tenant dashboards.

Binds tenant context for the full request lifecycle and guarantees
cleanup in a `finally` block so context never leaks into the next
request handled on the same thread/worker (important for WSGI worker
reuse, and doubly important once this runs under ASGI — see
tenants/context.py and ANSWERS.md).
"""
from django.http import JsonResponse

from .context import reset_current_tenant_id, set_current_tenant_id
from .models import Tenant


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = self._resolve_tenant(request)
        if tenant is None:
            return JsonResponse({"detail": "Unknown or missing tenant."}, status=400)

        token = set_current_tenant_id(tenant.id)
        request.tenant = tenant
        try:
            response = self.get_response(request)
        finally:
            # Runs even if the view raises — context must never survive
            # past this request, or the next request handled by this
            # worker could see the wrong tenant's data.
            reset_current_tenant_id(token)
        return response

    def _resolve_tenant(self, request):
        tenant_header = request.META.get("HTTP_X_TENANT_ID")
        if tenant_header:
            return Tenant.objects.filter(id=tenant_header).first()

        host = request.get_host().split(":")[0]
        subdomain = host.split(".")[0]
        return Tenant.objects.filter(subdomain=subdomain).first()
