from django.contrib import admin
from django.urls import include, path

from orders.views import OrderSummaryBrokenView, OrderSummaryFixedView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("silk/", include("silk.urls", namespace="silk")),
    # The "broken" endpoint reproduces the regression described in Section 1.
    path("api/orders/summary-broken/", OrderSummaryBrokenView.as_view()),
    # The fixed endpoint is what /api/orders/summary/ should actually be.
    path("api/orders/summary/", OrderSummaryFixedView.as_view()),
]
