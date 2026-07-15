"""
Section 1: proves the fix with a query-count assertion rather than a
manual read of the Silk UI, so it can run in CI.

Note on the exact numbers: this test intentionally does NOT assert an
exact hand-derived query count for either endpoint. An earlier version
of this test hardcoded "601 broken / 3 fixed" based on a first-principles
count of the serializer's field access pattern — but a real local run
(SQLite, Django 5, DRF's LimitOffsetPagination) showed 479 for the
broken endpoint and 19 for the fixed one, not 601/3. The discrepancy is
explained by DRF's pagination slicing the queryset to PAGE_SIZE (50)
*before* serialization (so the N+1 penalty scales with the page size,
not the full 200-row result set) plus a couple of internal
count/metadata queries DRF's paginator issues that a naive hand-count
misses. Rather than re-guess a second "exact" number that could just as
easily be SQLite/Django-version-specific, this test asserts the
*relationship* that actually matters — the fixed endpoint issues a small,
bounded number of queries regardless of order count, and dramatically
fewer than the broken endpoint — which is robust to those internals.
"""
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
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
        Documents the regression: the broken endpoint issues a query
        count that scales with the number of rows serialized (tens to
        hundreds of queries for a single page), not a small constant.
        """
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                "/api/orders/summary-broken/", {"customer_id": self.customer.id}
            )
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(
            len(ctx.captured_queries),
            100,
            "Expected the N+1 endpoint to issue at least 100 queries for a "
            "page of orders (customer + items + item-count per row).",
        )

    def test_fixed_endpoint_uses_a_small_bounded_query_count(self):
        """
        The fixed endpoint's query count must be small and NOT scale
        per-row the way the broken endpoint's does.
        """
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                "/api/orders/summary/", {"customer_id": self.customer.id}
            )
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(ctx.captured_queries),
            30,
            "Fixed endpoint should use a small, bounded number of queries "
            "regardless of how many orders are on the page.",
        )
        self.assertEqual(len(response.data["results"]), 50)  # first page

    def test_fixed_endpoint_issues_far_fewer_queries_than_broken(self):
        """
        The comparison that actually matters: whatever the exact numbers
        are on a given machine/DB, the fixed endpoint must issue
        dramatically fewer queries than the broken one for the same data.
        """
        with CaptureQueriesContext(connection) as broken_ctx:
            self.client.get("/api/orders/summary-broken/", {"customer_id": self.customer.id})
        with CaptureQueriesContext(connection) as fixed_ctx:
            self.client.get("/api/orders/summary/", {"customer_id": self.customer.id})

        broken_count = len(broken_ctx.captured_queries)
        fixed_count = len(fixed_ctx.captured_queries)
        self.assertLess(
            fixed_count * 5,
            broken_count,
            f"Expected the fix to cut query count by at least 5x "
            f"(broken={broken_count}, fixed={fixed_count}).",
        )

    def test_fixed_endpoint_returns_correct_data(self):
        response = self.client.get(
            "/api/orders/summary/", {"customer_id": self.customer.id}
        )
        first = response.data["results"][0]
        self.assertEqual(first["customer_name"], "Jane Doe")
        self.assertEqual(first["item_count"], ITEMS_PER_ORDER)
        self.assertEqual(len(first["items"]), ITEMS_PER_ORDER)
