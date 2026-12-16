from django.core.management.base import BaseCommand

from apps.restaurants.models import Restaurant


class Command(BaseCommand):
    help = "The web address of every restaurant's customer app, oldest first. Read by deploy/storefront_https.py."

    def handle(self, *args, **options):
        for restaurant in Restaurant.objects.filter(is_archived=False).order_by("created_at"):
            self.stdout.write(restaurant.pwa_host)
