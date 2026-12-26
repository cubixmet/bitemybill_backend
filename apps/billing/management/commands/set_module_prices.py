from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.billing.models import CatalogModule
from apps.restaurants.constants import CATALOG_MODULES


class Command(BaseCommand):
    help = "Show how live module prices differ from the price list in the code. --apply changes them."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, apply, **options):
        for code, name, _, price in CATALOG_MODULES:
            module = CatalogModule.objects.filter(code=code).first()
            if module is None or module.monthly_price == price:
                continue
            self.stdout.write(f"{name}: {module.monthly_price} -> {price}")
            if apply:
                module.monthly_price = Decimal(price)
                module.save(update_fields=["monthly_price", "updated_at"])
        self.stdout.write("Changed" if apply else "Nothing changed. Add --apply to change them")
