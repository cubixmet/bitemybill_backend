from django.core.management.base import BaseCommand

from apps.restaurants.models import Restaurant, Role


class Command(BaseCommand):
    help = "Give every restaurant its own copy of the starting roles. Safe to run again."

    def handle(self, *args, **options):
        made = sum(Role.give_starting_set(restaurant) for restaurant in Restaurant.objects.all())
        self.stdout.write(f"{made} roles added")
