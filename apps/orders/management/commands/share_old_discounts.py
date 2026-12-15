from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.orders.models import Order, OrderItem
from apps.orders.tax import share_discount


class Command(BaseCommand):
    """Share the discount of bills made before each dish kept its own part. Totals do not change."""

    help = "Give each dish on old discounted bills its part of the discount. Safe to run again."

    def handle(self, *args, **options):
        done = 0
        orders = Order.objects.filter(discount__gt=0).prefetch_related("items__modifiers")
        for order in orders.iterator(chunk_size=500):
            lines = sorted(order.items.all(), key=lambda line: (line.created_at, line.pk))
            amounts = [
                (line.unit_price + sum((extra.price for extra in line.modifiers.all()), Decimal("0"))) * line.quantity
                for line in lines
            ]
            changed = []
            for line, share in zip(lines, share_discount(amounts, order.discount)):
                if line.discount != share:
                    line.discount = share
                    changed.append(line)
            if changed:
                with transaction.atomic():
                    OrderItem.objects.bulk_update(changed, ["discount"])
                done += 1
        self.stdout.write(f"{done} bills updated")
