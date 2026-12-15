from django.core.management.base import BaseCommand

from apps.accounts.models import User
from apps.restaurants.models import Restaurant, RestaurantMembership, Role


class Command(BaseCommand):
    help = "Ensure owner@malabarkitchen.com has owner role on all memberships"

    def handle(self, *args, **options):
        owner_role = Role.objects.get(code="owner")
        u = User.objects.filter(email="owner@malabarkitchen.com").first()
        if not u:
            self.stderr.write("User not found")
            return
        for m in RestaurantMembership.objects.filter(user=u).select_related("restaurant", "role"):
            before = m.role.code
            if m.role_id != owner_role.id:
                m.role = owner_role
                m.save(update_fields=["role", "updated_at"])
                self.stdout.write(f"{m.restaurant.name}: {before} -> owner")
            else:
                self.stdout.write(f"{m.restaurant.name}: already owner")

        self.stdout.write("Members who can edit settings:")
        for r in Restaurant.objects.filter(memberships__user=u).distinct():
            self.stdout.write(f"== {r.name} ==")
            for m in RestaurantMembership.objects.filter(restaurant=r, is_active=True).select_related(
                "user", "role"
            ):
                can = m.has_permission("settings", "Edit")
                self.stdout.write(f"  {m.user.email} · {m.role.code} · can_edit_settings={can}")
