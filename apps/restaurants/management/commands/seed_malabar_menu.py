from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils.text import slugify

from apps.accounts.models import User
from apps.menu.models import MenuCategory, MenuItem
from apps.restaurants.models import RestaurantMembership


CATALOG = [
    (
        "Breakfast",
        "🥞",
        "Served till 11 AM",
        0,
        [
            ("Appam & Stew", "Soft appam with vegetable stew", "90", True, 12, ["breakfast"]),
            ("Puttu & Kadala", "Steamed rice puttu with black chickpea curry", "80", True, 12, ["breakfast"]),
            ("Pathiri & Chicken", "Rice pathiri with pepper chicken", "120", False, 15, ["breakfast"]),
        ],
    ),
    (
        "Biriyani",
        "🍛",
        "Malabar dum style",
        1,
        [
            ("Chicken Biriyani", "Kaima rice with masala chicken, fried onion and ghee", "180", False, 20, ["biriyani", "bestseller"]),
            ("Mutton Biriyani", "Slow-cooked mutton dum biriyani", "260", False, 25, ["biriyani"]),
            ("Fish Biriyani", "Coastal fish biriyani with coconut gravy notes", "220", False, 22, ["biriyani"]),
            ("Veg Biriyani", "Vegetable dum biriyani with raita", "140", True, 18, ["biriyani", "veg"]),
        ],
    ),
    (
        "Main Course",
        "🍽️",
        "Curries and roasts",
        2,
        [
            ("Chicken Roast", "Dark roasted Kerala-style chicken", "190", False, 18, ["main"]),
            ("Beef Fry", "Peppery slow-fried beef", "210", False, 20, ["main"]),
            ("Meen Mulakittathu", "Spicy red fish curry", "200", False, 18, ["main", "seafood"]),
        ],
    ),
    (
        "Porotta",
        "🫓",
        "Fresh off the griddle",
        3,
        [
            ("Porotta", "Flaky Malabar porotta", "20", True, 8, ["porotta"]),
            ("Egg Porotta", "Porotta stuffed with spiced egg", "45", False, 10, ["porotta"]),
            ("Chilli Porotta", "Torn porotta tossed in chilli masala", "110", False, 12, ["porotta"]),
        ],
    ),
    (
        "Curries",
        "🍲",
        "Pair with porotta or rice",
        4,
        [
            ("Chicken Curry", "Home-style coconut chicken curry", "160", False, 15, ["curry"]),
            ("Mutton Curry", "Rich mutton gravy", "220", False, 18, ["curry"]),
            ("Veg Kurma", "Mild vegetable kurma", "120", True, 12, ["curry", "veg"]),
            ("Dal Fry", "Tempered yellow dal", "90", True, 10, ["curry", "veg"]),
        ],
    ),
    (
        "Snacks",
        "🥙",
        "Tea-time favourites",
        5,
        [
            ("Chicken Roll", "Crispy roll with pepper chicken", "70", False, 10, ["snacks"]),
            ("Samosa", "Potato samosa (2 pcs)", "40", True, 8, ["snacks", "veg"]),
            ("Cutlet", "Beef cutlet (2 pcs)", "60", False, 10, ["snacks"]),
        ],
    ),
    (
        "Beverages",
        "🥤",
        "Hot and cold",
        6,
        [
            ("Sulaimani", "Black lemon tea", "25", True, 5, ["beverages"]),
            ("Chai", "Kerala milk tea", "20", True, 5, ["beverages"]),
            ("Lime Soda", "Fresh lime soda", "40", True, 5, ["beverages"]),
            ("Watermelon Juice", "Fresh pressed", "60", True, 6, ["beverages"]),
        ],
    ),
    (
        "Desserts",
        "🍮",
        "House specials",
        7,
        [
            ("Ada Pradhaman", "Festival payasam", "80", True, 8, ["desserts", "veg"]),
            ("Caramel Custard", "Chilled custard", "70", True, 8, ["desserts", "veg"]),
        ],
    ),
]


def unique_slug(restaurant, name, exclude_id=None):
    root = slugify(name)[:70] or "category"
    candidate = root
    n = 2
    while True:
        qs = MenuCategory.objects.filter(restaurant=restaurant, slug=candidate, deleted_at__isnull=True)
        if exclude_id:
            qs = qs.exclude(pk=exclude_id)
        if not qs.exists():
            return candidate
        candidate = f"{root}-{n}"
        n += 1


class Command(BaseCommand):
    help = "Seed rich menu categories/items for owner@malabarkitchen.com (Malabar Kitchen)"

    def handle(self, *args, **options):
        email = "owner@malabarkitchen.com"
        u = User.objects.filter(email=email).first()
        if not u:
            self.stderr.write(f"User {email} not found")
            return

        memberships = RestaurantMembership.objects.filter(user=u).select_related("restaurant")
        restaurants = [m.restaurant for m in memberships if m.restaurant.name == "Malabar Kitchen"]
        if not restaurants:
            restaurants = [m.restaurant for m in memberships]

        for r in restaurants:
            created_cats = 0
            created_items = 0
            cat_map = {}
            for name, emoji, desc, sort_order, items in CATALOG:
                cat = MenuCategory.objects.filter(restaurant=r, name=name, deleted_at__isnull=True).first()
                if not cat:
                    cat = MenuCategory.objects.create(
                        restaurant=r,
                        name=name,
                        slug=unique_slug(r, name),
                        emoji=emoji,
                        description=desc,
                        sort_order=sort_order,
                        is_active=True,
                        created_by=u,
                    )
                    created_cats += 1
                else:
                    cat.emoji = emoji or cat.emoji
                    cat.description = desc or cat.description
                    cat.sort_order = sort_order
                    cat.is_active = True
                    if not cat.slug:
                        cat.slug = unique_slug(r, name, exclude_id=cat.id)
                    cat.save()
                cat_map[name] = cat

                for item_name, item_desc, price, is_veg, prep, tags in items:
                    item = MenuItem.objects.filter(
                        restaurant=r, name=item_name, deleted_at__isnull=True
                    ).first()
                    if not item:
                        item = MenuItem.objects.create(
                            restaurant=r,
                            category=cat,
                            name=item_name,
                            description=item_desc,
                            price=Decimal(price),
                            cost=(Decimal(price) * Decimal("0.45")).quantize(Decimal("0.01")),
                            is_available=True,
                            is_veg=is_veg,
                            prep_minutes=prep,
                            tags=tags,
                            created_by=u,
                        )
                        created_items += 1
                    else:
                        item.category = cat
                        item.description = item_desc
                        item.price = Decimal(price)
                        item.is_veg = is_veg
                        item.prep_minutes = prep
                        item.tags = tags
                        item.is_available = True
                        item.save()
                    item.categories.set([cat])

            mains = MenuCategory.objects.filter(restaurant=r, name="Mains", deleted_at__isnull=True).first()
            if mains and "Main Course" in cat_map:
                leftover = MenuItem.objects.filter(restaurant=r, category=mains, deleted_at__isnull=True)
                for it in leftover:
                    it.category = cat_map["Main Course"]
                    it.save(update_fields=["category", "updated_at"])
                    it.categories.add(cat_map["Main Course"])
                if not MenuItem.objects.filter(
                    restaurant=r, categories=mains, deleted_at__isnull=True
                ).exists():
                    mains.soft_delete()

            self.stdout.write(
                self.style.SUCCESS(
                    f"{r.name}: +{created_cats} cats, +{created_items} items · "
                    f"total {MenuCategory.objects.filter(restaurant=r, deleted_at__isnull=True).count()} cats / "
                    f"{MenuItem.objects.filter(restaurant=r, deleted_at__isnull=True).count()} items"
                )
            )
