from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.billing import charging
from apps.billing.models import (
    BillingCoupon,
    CatalogModule,
    CouponRedemption,
    RestaurantModule,
    Wallet,
    WalletTransaction,
)
from apps.restaurants.constants import (
    CATALOG_MODULES,
    DEFAULT_MODULES,
    PERMISSION_ACTIONS,
    PERMISSION_SCOPES,
    ROLE_GRANTS,
    ROLE_META,
)
from apps.restaurants.models import Permission, Restaurant, RestaurantMembership, RestaurantSettings, Role

WEBSITE_MODULE_ALIASES = {
    "orders-pos": "orders",
    "online-ordering": "online",
    "multi-branch": "multi_branch",
    "custom-website": "custom_storefront",
}


def ensure_catalog_and_roles():
    for scope in PERMISSION_SCOPES:
        for action in PERMISSION_ACTIONS:
            Permission.objects.get_or_create(scope=scope, action=action)
    for code, (name, desc) in ROLE_META.items():
        role, _ = Role.objects.get_or_create(code=code, defaults={"name": name, "description": desc})
        grants = ROLE_GRANTS[code]
        wanted = []
        for scope, actions in grants.items():
            acts = PERMISSION_ACTIONS if actions == "*" else actions
            wanted.extend(list(Permission.objects.filter(scope=scope, action__in=acts)))
        role.permissions.set(wanted)
    aliases = {
        "orders": ["orders-pos"],
        "online": ["online-ordering", "customer-app", "customer_app"],
        "custom_storefront": ["custom-website", "white-label", "storefront-api"],
        "multi_branch": ["multi-branch"],
        "accounting": ["accounts"],
    }
    for code, name, group, price in CATALOG_MODULES:
        mod, created = CatalogModule.objects.get_or_create(
            code=code,
            defaults={"name": name, "group": group, "monthly_price": Decimal(price), "is_active": True},
        )
        # Not the price: it changes only on purpose, in the admin or with `set_module_prices`.
        if not created and (mod.name, mod.group) != (name, group):
            mod.name, mod.group = name, group
            mod.save(update_fields=["name", "group", "updated_at"])
        extra = aliases.get(code)
        if extra and not mod.aliases:
            mod.aliases = extra
            mod.save(update_fields=["aliases"])
    ensure_default_coupons()


def ensure_default_coupons():
    BillingCoupon.objects.update_or_create(
        code="WELCOME1MO",
        defaults={
            "name": "Welcome — 1 month of enabled modules",
            "kind": BillingCoupon.Kind.MONTHS_OF_ENABLED,
            "fixed_amount": Decimal("0"),
            "months": 1,
            "max_redemptions": None,
            "per_restaurant_once": True,
            "is_active": True,
            "auto_apply_on_provision": True,
            "starts_at": None,
            "ends_at": None,
        },
    )
    # Only one auto-apply coupon should be active.
    BillingCoupon.objects.filter(auto_apply_on_provision=True).exclude(code="WELCOME1MO").update(
        auto_apply_on_provision=False
    )


def resolve_module_codes(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [c.strip() for c in raw.split(",") if c.strip()]
    alias_map = dict(WEBSITE_MODULE_ALIASES)
    for m in CatalogModule.objects.filter(is_active=True):
        alias_map[m.code] = m.code
        for alias in m.aliases or []:
            alias_map[str(alias)] = m.code
    resolved = []
    for c in raw:
        code = alias_map.get(c, c)
        if code not in resolved:
            resolved.append(code)
    return resolved


def fulfill_setup_request(lead, *, mods=None, send_invite: bool = True) -> dict:
    """
    Create (or reuse) the owner user + restaurant from a website setup lead,
    apply welcome wallet credit for enabled modules, and email a magic link.
    """
    from django.contrib.auth import get_user_model

    from apps.accounts.invite import send_set_password_email

    User = get_user_model()
    email = (lead.email or "").strip().lower()
    if not email or "@" not in email or email == "unknown@example.com":
        raise ValidationError("A valid email is required to open the app")

    owner_name = (lead.owner_name or "").strip() or email.split("@")[0]
    phone = (lead.phone or "").strip()
    resto_name = (lead.restaurant_name or "").strip() or f"{owner_name}'s restaurant"
    module_codes = list(mods and [m.code for m in mods] or lead.module_codes or [])

    user = User.objects.filter(email__iexact=email).first()
    created_user = False
    if not user:
        user = User.objects.create_user(
            email=email,
            password=None,
            display_name=owner_name,
            phone=phone,
            user_kind="staff",
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        created_user = True
    else:
        updates = []
        if owner_name and not (user.display_name or "").strip():
            user.display_name = owner_name
            updates.append("display_name")
        if phone and not (user.phone or "").strip():
            user.phone = phone
            updates.append("phone")
        if updates:
            user.save(update_fields=updates)

    membership = (
        RestaurantMembership.objects.filter(
            user=user,
            is_active=True,
            restaurant__name__iexact=resto_name,
        )
        .select_related("restaurant")
        .first()
    )
    created_restaurant = False
    if membership:
        restaurant = membership.restaurant
    else:
        restaurant = provision_restaurant(
            owner=user,
            name=resto_name,
            restaurant_type=getattr(lead, "restaurant_type", "") or "",
            owner_name=owner_name,
            email=email,
            phone=phone,
            modules=module_codes or None,
        )
        created_restaurant = True

    wallet, _ = Wallet.objects.get_or_create(restaurant=restaurant)
    total, _ = monthly_usage_total(restaurant)
    magic_link = None
    if send_invite:
        magic_link = send_set_password_email(
            user,
            restaurant_name=restaurant.name,
            invite=True,
            monthly_credit=f"{wallet.balance:.0f}" if wallet.balance else f"{total:.0f}",
        )
    return {
        "user": user,
        "restaurant": restaurant,
        "wallet": wallet,
        "monthly_total": total,
        "created_user": created_user,
        "created_restaurant": created_restaurant,
        "magic_link": magic_link,
    }


def unique_slug(name: str) -> str:
    # The slug is also the web address ({slug}-app.…), where a part holds 63 characters and no "_".
    base = slugify(name).replace("_", "-")[:50].strip("-") or "restaurant"
    slug = base
    i = 2
    while Restaurant.objects.filter(slug=slug).exists():
        slug = f"{base}-{i}"
        i += 1
    return slug


@transaction.atomic
def provision_restaurant(*, owner, name, restaurant_type="", address="", owner_name="", email="", phone="", modules=None):
    ensure_catalog_and_roles()
    initials = "".join([p[0] for p in name.split()[:2]]).upper() or "R"
    restaurant = Restaurant.objects.create(
        name=name,
        slug=unique_slug(name),
        owner_name=owner_name or owner.name,
        email=email or owner.email,
        phone=phone or owner.phone,
        restaurant_type=restaurant_type,
        address=address,
        initials=initials,
        order_prefix=initials[:3] or "BB",
    )
    RestaurantSettings.objects.create(restaurant=restaurant)
    Wallet.objects.create(restaurant=restaurant, balance=Decimal("0"), billing_from=timezone.localdate())
    owner_role = Role.objects.get(code="owner")
    RestaurantMembership.objects.create(user=owner, restaurant=restaurant, role=owner_role)
    Role.give_starting_set(restaurant)
    codes = list(modules or DEFAULT_MODULES)
    codes = resolve_module_codes(codes) or list(DEFAULT_MODULES)
    # Free todos module is always on — never billed
    if "todos" not in codes:
        codes.append("todos")
    for code in codes:
        mod = CatalogModule.objects.filter(code=code).first()
        if not mod:
            continue
        RestaurantModule.objects.get_or_create(restaurant=restaurant, module=mod, defaults={"enabled": True})
    if "expenses" in codes:
        from apps.expenses.defaults import ensure_default_expense_categories

        ensure_default_expense_categories(restaurant)
    if "accounting" in codes:
        from apps.accounting.defaults import ensure_chart_of_accounts

        ensure_chart_of_accounts(restaurant)

    welcome = (
        BillingCoupon.objects.filter(auto_apply_on_provision=True, is_active=True)
        .order_by("-updated_at")
        .first()
    )
    if welcome:
        redeem_coupon(restaurant, welcome.code, user=owner, allow_inactive=False)

    return restaurant


def enabled_module_codes(restaurant):
    return list(
        RestaurantModule.objects.filter(restaurant=restaurant, enabled=True).values_list("module__code", flat=True)
    )


def monthly_usage_total(restaurant):
    total = Decimal("0")
    lines = []
    qs = RestaurantModule.objects.filter(restaurant=restaurant, enabled=True).select_related("module")
    for link in qs:
        amt = link.module.monthly_price
        total += amt
        lines.append((link.module, link.module.name, amt))
    return total, lines


def coupon_credit_amount(coupon: BillingCoupon, restaurant) -> Decimal:
    if coupon.kind == BillingCoupon.Kind.FIXED:
        return Decimal(coupon.fixed_amount or 0)
    months = max(1, int(coupon.months or 1))
    total, _ = monthly_usage_total(restaurant)
    # With GST, or the free month would not last a month.
    return charging.with_tax(total * months)


@transaction.atomic
def redeem_coupon(restaurant, code: str, *, user=None, allow_inactive=False):
    raw = (code or "").strip().upper()
    if not raw:
        raise ValidationError("Coupon code is required")

    coupon = BillingCoupon.objects.select_for_update().filter(code__iexact=raw).first()
    if not coupon:
        raise ValidationError("Invalid coupon code")
    if not coupon.is_active and not allow_inactive:
        raise ValidationError("Coupon is inactive")

    now = timezone.now()
    if coupon.starts_at and now < coupon.starts_at:
        raise ValidationError("Coupon is not active yet")
    if coupon.ends_at and now > coupon.ends_at:
        raise ValidationError("Coupon has expired")

    if coupon.per_restaurant_once and CouponRedemption.objects.filter(coupon=coupon, restaurant=restaurant).exists():
        raise ValidationError("Coupon already redeemed for this restaurant")

    if coupon.max_redemptions is not None:
        used = CouponRedemption.objects.filter(coupon=coupon).count()
        if used >= coupon.max_redemptions:
            raise ValidationError("Coupon redemption limit reached")

    amount = coupon_credit_amount(coupon, restaurant)
    if amount <= 0:
        raise ValidationError("Coupon credit amount is zero")

    wallet = apply_top_up(
        restaurant,
        amount,
        method="Coupon",
        description=f"Coupon {coupon.code}: {coupon.name or coupon.kind}",
        entry_type=WalletTransaction.Type.COUPON,
    )
    CouponRedemption.objects.create(
        coupon=coupon,
        restaurant=restaurant,
        redeemed_by=user,
        amount_credited=amount,
    )
    return {"coupon": coupon, "amount": amount, "wallet": wallet}


@transaction.atomic
def apply_top_up(
    restaurant,
    amount: Decimal,
    *,
    method="Razorpay",
    payment_id=None,
    description=None,
    entry_type=WalletTransaction.Type.TOP_UP,
):
    """Add money. Unpaid bills it covers are paid at once."""
    wallet = charging.lock_wallet(restaurant)
    wallet.balance += Decimal(amount)
    WalletTransaction.objects.create(
        wallet=wallet,
        restaurant=restaurant,
        entry_type=entry_type,
        amount=amount,
        balance_after=wallet.balance,
        description=description or f"Wallet top-up via {method}",
        method=method,
        razorpay_payment_id=payment_id or None,
    )
    return charging.settle(restaurant, wallet)
