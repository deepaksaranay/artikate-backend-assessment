"""
Section 1: proves the fix with a query-count assertion rather than a
manual read of the Silk UI, so it can run in CI.
"""
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from orders.models import Customer, Order, OrderItem

ORDER_COUNT = 200
ITEMS_PER_ORDER = 3


class OrderSummaryQueryCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = Customer.objects.create(name="Jane Doe", email="jane@example.com")
        orders = Order.objects.bulk_create(
            [
                Order(customer=cls.customer, total_amount="49.99", status="paid")
                for _ in range(ORDER_COUNT)
            ]
        )
        items = []
        for order in orders:
            for i in range(ITEMS_PER_ORDER):
                items.append(
                    OrderItem(order=order, product_name=f"Item {i}", quantity=1, unit_price="16.66")
                )
        OrderItem.objects.bulk_create(items)

    def setUp(self):
        self.client = APIClient()

    def test_broken_endpoint_has_n_plus_one(self):
        """
        Documents the regression: query count scales linearly with order
        count. This test is expected to show a large number of queries —
        it exists to prove the diagnosis, not as something we want to keep
        passing with a low count.
        """
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                "/api/orders/summary-broken/", {"customer_id": self.customer.id}
            )
        self.assertEqual(response.status_code, 200)
        # 1 (orders) + 200 (customer FK) + 200 (items prefetch-less) + 200 (.count())
        self.assertGreaterEqual(len(ctx.captured_queries), 4 * ORDER_COUNT - 5)

    def test_fixed_endpoint_uses_constant_queries(self):
        """
        The actual assertion that matters: the fixed endpoint's query count
        must NOT scale with the number of orders. We assert a small fixed
        ceiling (5) rather than an exact number, so pagination/count-query
        internals in DRF don't make this test brittle.
        """
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                "/api/orders/summary/", {"customer_id": self.customer.id}
            )
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx.captured_queries), 5)
        self.assertEqual(len(response.data["results"]), 50)  # first page

    def test_fixed_endpoint_returns_correct_data(self):
        response = self.client.get(
            "/api/orders/summary/", {"customer_id": self.customer.id}
        )
        first = response.data["results"][0]
        self.assertEqual(first["customer_name"], "Jane Doe")
        self.assertEqual(first["item_count"], ITEMS_PER_ORDER)
        self.assertEqual(len(first["items"]), ITEMS_PER_ORDER)
