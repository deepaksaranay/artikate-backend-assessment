from django.core.management.base import BaseCommand
from django.db import transaction

from orders.models import Customer, Order, OrderItem


class Command(BaseCommand):
    help = "Seed a customer with N orders for reproducing the Section 1 N+1 regression."

    def add_arguments(self, parser):
        parser.add_argument("--customer-id", type=int, default=1)
        parser.add_argument("--orders", type=int, default=200)
        parser.add_argument("--items-per-order", type=int, default=3)

    @transaction.atomic
    def handle(self, *args, **options):
        customer, _ = Customer.objects.get_or_create(
            id=options["customer_id"],
            defaults={"name": "Load Test Customer", "email": "loadtest@example.com"},
        )
        orders = Order.objects.bulk_create(
            [
                Order(customer=customer, total_amount="49.99", status="paid")
                for _ in range(options["orders"])
            ]
        )
        items = []
        for order in orders:
            for i in range(options["items_per_order"]):
                items.append(
                    OrderItem(order=order, product_name=f"Item {i}", quantity=1, unit_price="16.66")
                )
        OrderItem.objects.bulk_create(items)
        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded customer {customer.id} with {len(orders)} orders / "
                f"{len(items)} items."
            )
        )
