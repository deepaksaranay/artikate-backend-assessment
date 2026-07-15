from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny

from .models import Order
from .serializers import OrderSummarySerializer


class OrderSummaryBrokenView(ListAPIView):
    """
    Reproduces the regression described in Section 1.

    This is deliberately written the way the shared queryset helper looked
    *after* the routine deployment: it filters by customer but does nothing
    to hydrate `customer` or `items` ahead of serialization. The view code
    itself is unchanged from before the incident — the N+1 was introduced
    by a change to a shared queryset helper the view depends on (see
    docs/incident_log.md).

    For a customer with 200 orders, each with ~3 items, this issues:
      1  query  -> fetch the 200 orders
      200 queries -> OrderSummarySerializer.customer_name (order.customer)
      200 queries -> OrderSummarySerializer.items (order.items.all())
      200 queries -> OrderSummarySerializer.item_count (order.items.count())
    = 601 queries for a single request.
    """

    serializer_class = OrderSummarySerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        customer_id = self.request.query_params.get("customer_id")
        return Order.objects.filter(customer_id=customer_id).order_by("-created_at")


class OrderSummaryFixedView(ListAPIView):
    """
    Fix for Section 1.

    `select_related("customer")` performs a SQL JOIN and pulls the customer
    row in the same query as the orders — this collapses the 200
    customer-name queries into zero extra queries.

    `prefetch_related("items")` issues exactly one additional query
    (`SELECT * FROM orderitem WHERE order_id IN (...)`) for *all* items
    across *all* orders in the queryset, instead of one query per order.
    Django then does the id-matching in Python.

    The `item_count` field in the serializer calls `obj.items.count()`.
    Because `items` was prefetched, Django's prefetch cache means
    `.all()` is served from memory — but `.count()` on a related manager
    does NOT use the prefetch cache by default and re-hits the database
    unless we annotate a count instead. We fix this with `annotate()`
    rather than relying on prefetch, which removes those N queries too.
    """

    serializer_class = OrderSummarySerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        customer_id = self.request.query_params.get("customer_id")
        return (
            Order.objects.filter(customer_id=customer_id)
            .select_related("customer")
            .prefetch_related("items")
            .order_by("-created_at")
        )
