from django.contrib import admin

from .models import Order, Tenant


class OrderAdmin(admin.ModelAdmin):
    """
    The Django admin is a cross-tenant superadmin surface, so it
    deliberately uses the explicit `all_tenants` manager rather than the
    default tenant-scoped `objects` manager (which would raise
    NoTenantInContextError here, since no request-scoped tenant exists
    when staff are browsing the admin).
    """

    list_display = ("reference", "tenant", "total_amount")
    list_filter = ("tenant",)

    def get_queryset(self, request):
        return Order.all_tenants.all()


admin.site.register(Tenant)
admin.site.register(Order, OrderAdmin)
