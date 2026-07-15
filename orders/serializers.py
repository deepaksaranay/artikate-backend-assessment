from rest_framework import serializers

from .models import Order, OrderItem


class OrderItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItem
        fields = ["id", "product_name", "quantity", "unit_price"]


class OrderSummarySerializer(serializers.ModelSerializer):
    """
    Serializes an Order plus its items and customer name.

    This is the serializer the mobile dashboard consumes. Note that it
    touches `order.customer.name` and `order.items.all()` for every row —
    that is the surface area where the N+1 regression in Section 1 lives.
    """

    customer_name = serializers.CharField(source="customer.name")
    items = OrderItemSerializer(many=True, read_only=True)
    item_count = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = ["id", "customer_name", "total_amount", "status", "items", "item_count"]

    def get_item_count(self, obj):
        # IMPORTANT: obj.items.count() always issues a fresh COUNT(*) query,
        # even when `items` was prefetched — .count() does not consult the
        # prefetch cache. len(obj.items.all()) does: if `items` is already
        # in obj._prefetched_objects_cache, .all() returns the cached
        # queryset and len() evaluates it in Python with zero extra queries.
        # If it wasn't prefetched, this falls back to one query as normal.
        return len(obj.items.all())
