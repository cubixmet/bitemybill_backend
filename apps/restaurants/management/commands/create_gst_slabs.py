from django.core.management.base import BaseCommand
from django.db import transaction

from apps.menu.models import MenuItem
from apps.restaurants.models import Restaurant, RestaurantSettings, TaxSlab


class Command(BaseCommand):
    help = "Give every restaurant its 5% GST slab, and one for each rate it already uses. Safe to repeat."

    @transaction.atomic
    def handle(self, *args, **options):
        before = TaxSlab.objects.count()
        for restaurant in Restaurant.objects.all():
            shop, _ = RestaurantSettings.objects.get_or_create(restaurant=restaurant)
            own = MenuItem.objects.filter(restaurant=restaurant, tax_rate__isnull=False)
            TaxSlab.ensure(
                restaurant.pk, TaxSlab.USUAL_RATE, shop.tax_rate, *own.order_by().values_list("tax_rate", flat=True).distinct()
            )
        self.stdout.write(f"{TaxSlab.objects.count() - before} GST slabs added")
