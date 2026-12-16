from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from rest_framework import permissions, serializers, status
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.common.audit import client_ip, log_action
from apps.accounts.serializers import issue_tokens
from apps.accounts.views import LoginThrottle
from apps.customers.models import CustomerAddress, CustomerMessage, RestaurantCustomer
from apps.loyalty import services as loyalty
from apps.notifications.kinds import CUSTOMER
from apps.notifications.models import Notification, PushDevice
from apps.notifications.services import notify
from apps.notifications.views import AlertChoiceView, DeviceView, NotificationSerializer, mark_read, with_read
from apps.menu.models import MenuCategory, MenuItem
from apps.menu.views import MenuCategorySerializer, PublicMenuItemSerializer
from apps.orders.models import DiningTable, Order, TableSession
from apps.orders.services import cancel_order, create_order, send_kot
from apps.orders.tax import public_tax_settings
from apps.orders.views import OrderSerializer
from apps.restaurants.models import Restaurant


User = get_user_model()


class StorefrontMixin:
    permission_classes = [permissions.AllowAny]

    def restaurant(self):
        return get_object_or_404(Restaurant, slug=self.kwargs["slug"], is_archived=False)


class StorefrontHomeView(StorefrontMixin, APIView):
    def get(self, request, slug):
        r = self.restaurant()
        settings_obj = getattr(r, "settings", None)
        return Response(
            {
                "id": str(r.id),
                "name": r.name,
                "slug": r.slug,
                "description": r.description,
                "address": r.address,
                "city": r.city,
                "phone": r.phone,
                "theme": r.theme,
                "pwa_url": r.pwa_url,
                "pwa_host": r.pwa_host,
                "custom_domain": r.custom_domain,
                "settings": {
                    **public_tax_settings(r),
                    "delivery_fee": settings_obj.delivery_fee if settings_obj else 40,
                    "packaging_fee": settings_obj.packaging_fee if settings_obj else 15,
                    "min_order": settings_obj.min_order if settings_obj else 300,
                    "opening_time": settings_obj.opening_time if settings_obj else "11:00",
                    "closing_time": settings_obj.closing_time if settings_obj else "23:00",
                },
            }
        )


class StorefrontMenuView(StorefrontMixin, APIView):
    def get(self, request, slug):
        r = self.restaurant()
        cats = (
            MenuCategory.objects.filter(restaurant=r, deleted_at__isnull=True, is_active=True)
            .annotate(
                item_count=Count(
                    "menu_items",
                    filter=Q(menu_items__deleted_at__isnull=True, menu_items__is_available=True),
                    distinct=True,
                )
            )
            .order_by("sort_order", "name")
            .prefetch_related(
                Prefetch(
                    "menu_items",
                    queryset=MenuItem.objects.filter(
                        restaurant=r, deleted_at__isnull=True, is_available=True
                    ).prefetch_related("modifier_groups__options", "categories"),
                )
            )
        )
        items = (
            MenuItem.objects.filter(restaurant=r, deleted_at__isnull=True, is_available=True)
            .exclude(offer_from__gt=timezone.localdate())
            .exclude(offer_until__lt=timezone.localdate())
            .select_related("category")
            .prefetch_related("categories", "modifier_groups__options", "components__item")
        )
        ctx = {"request": request, "include_items": False, "restaurant": r}
        return Response(
            {
                "categories": MenuCategorySerializer(cats, many=True, context=ctx).data,
                "items": PublicMenuItemSerializer(items, many=True, context=ctx).data,
            }
        )


class StorefrontTablesView(StorefrontMixin, APIView):
    def get(self, request, slug):
        r = self.restaurant()
        tables = DiningTable.objects.filter(restaurant=r)
        return Response([{"id": str(t.id), "code": t.code, "zone": t.zone, "seats": t.seats, "status": t.status, "join_code": t.join_code} for t in tables])

    def post(self, request, slug):
        r = self.restaurant()
        join_code = request.data.get("join_code")
        table_code = request.data.get("table_code")
        tables = DiningTable.objects.filter(restaurant=r)
        table = (tables.filter(join_code=join_code).first() if join_code else None) or (
            tables.filter(code=table_code).first() if table_code else None
        )
        if not table:
            return Response({"detail": "Table not found"}, status=404)
        session = TableSession.objects.filter(table=table).exclude(status=TableSession.Status.CLOSED).first()
        if not session:
            session = TableSession.objects.create(restaurant=r, table=table)
            table.status = DiningTable.Status.OCCUPIED
            table.save(update_fields=["status"])
        return Response({"id": str(session.id), "table": table.code, "status": session.status})


class StorefrontBillView(StorefrontMixin, APIView):
    """A guest at a table asks for the bill. Staff are told once."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug, pk):
        Status = TableSession.Status
        session = get_object_or_404(TableSession.objects.select_related("table"), restaurant=self.restaurant(), pk=pk)
        if session.status == Status.CLOSED or not session.orders.filter(created_by=request.user).exists():
            raise ValidationError({"detail": "Order something at this table first"})
        with transaction.atomic():
            asked = TableSession.objects.filter(pk=pk, status=Status.OPEN).update(status=Status.BILL_REQUESTED)
            if asked:
                notify(
                    session.restaurant,
                    "bill_requested",
                    f"Table {session.table.code} asked for the bill",
                    "Take the bill to the table and collect the payment.",
                )
        return Response({"id": str(session.pk), "status": Status.BILL_REQUESTED})


def _storefront_charges(restaurant, order_type):
    settings_obj = getattr(restaurant, "settings", None)
    delivery = order_type == Order.Type.DELIVERY
    packed = order_type != Order.Type.DINE_IN
    return {
        "discount": Decimal("0"),
        "delivery_fee": settings_obj.delivery_fee if settings_obj and delivery else Decimal("0"),
        "packaging_fee": settings_obj.packaging_fee if settings_obj and packed else Decimal("0"),
    }


def _minimum_order(restaurant, order_type):
    settings_obj = getattr(restaurant, "settings", None)
    if settings_obj and order_type == Order.Type.DELIVERY:
        return settings_obj.min_order
    return Decimal("0")


class StorefrontCheckoutView(StorefrontMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        r = self.restaurant()
        data = dict(request.data)
        data.setdefault("channel", Order.Channel.PWA)
        if data.get("order_type") == "dine_in":
            data["channel"] = Order.Channel.QR
        customer = _customer_for_user(r, request.user, create=True)
        data["customer"] = customer.id
        data.setdefault("customer_name", customer.name)
        data.setdefault("customer_phone", customer.phone)
        from apps.orders.views import OrderWriteSerializer

        ser = OrderWriteSerializer(data=data)
        ser.is_valid(raise_exception=True)
        validated = ser.validated_data
        # The restaurant sets charges. Never trust a discount or fee sent by the customer.
        validated.update(_storefront_charges(r, validated["order_type"]))
        with transaction.atomic():
            order = create_order(restaurant=r, user=request.user, data=validated)
            # Another round means they are not ready for the bill yet.
            TableSession.objects.filter(pk=order.session_id, status=TableSession.Status.BILL_REQUESTED).update(
                status=TableSession.Status.OPEN
            )
            minimum = _minimum_order(r, order.order_type)
            if order.subtotal < minimum:
                raise ValidationError({"detail": f"Minimum order for delivery is ₹{minimum:g}"})
            send_kot(order, request.user)
            where = f"Table {order.table.code}" if order.table else order.get_order_type_display()
            count = sum(line.quantity for line in order.items.all())
            notify(
                r,
                "new_order",
                f"New order {order.number} · {where}",
                f"{order.customer_name or 'Guest'} · {count:g} items · ₹{order.total:.2f}",
                key=f"order:{order.pk}:new",
            )
        request.restaurant = r
        log_action(request, "order.placed_by_guest", order, {"total": order.total, "type": order.get_order_type_display()})
        return Response(OrderSerializer(order).data, status=201)


class StorefrontOrdersView(StorefrontMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug, pk=None):
        r = self.restaurant()
        qs = Order.objects.filter(restaurant=r, created_by=request.user).prefetch_related("items__modifiers", "payments")
        if pk:
            order = get_object_or_404(qs, pk=pk)
            return Response(OrderSerializer(order).data)
        return Response(OrderSerializer(qs[:50], many=True).data)


class StorefrontOrderCancelView(StorefrontMixin, APIView):
    """A customer may cancel their own order until the kitchen starts it."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug, pk):
        order = get_object_or_404(Order, restaurant=self.restaurant(), created_by=request.user, pk=pk)
        order = cancel_order(order, by_customer=True, user=request.user)
        request.restaurant = order.restaurant
        log_action(request, "order.cancelled_by_guest", order, {"total": order.total})
        return Response(OrderSerializer(order).data)


def _customer_for_user(restaurant, user, *, create=False):
    """The customer record behind a signed-in guest.

    Nobody checks that a phone number belongs to the person who typed it. So a saved customer who
    holds points or an account balance is linked only when the email on their record matches too.
    """
    customers = RestaurantCustomer.objects.filter(restaurant=restaurant)
    if customer := customers.filter(user=user).first():
        return customer
    phone = user.phone or user.email
    digits = "".join(c for c in user.phone if c.isdigit())[-10:]
    saved = customers.filter(phone__endswith=digits) if len(digits) == 10 else customers.filter(phone=phone)
    saved = list(saved.order_by("created_at")[:20])
    customer = next((c for c in saved if c.user_id is None and _may_link(c, user)), None)
    if customer:
        customer.user = user
        customer.source = RestaurantCustomer.Source.APP
        customer.save(update_fields=["user", "source", "updated_at"])
        return customer
    if not create:
        return None
    if saved:
        raise ValidationError(
            {
                "detail": "This mobile number already has points or an account here. Ask the restaurant to add "
                "your email to your customer details, then try again."
            }
        )
    return RestaurantCustomer.objects.create(
        restaurant=restaurant,
        phone=phone,
        name=user.name or phone,
        email=user.email or "",
        user=user,
        source=RestaurantCustomer.Source.APP,
    )


def _may_link(customer, user) -> bool:
    if customer.email and customer.email.lower() == user.email.lower():
        return True
    return not customer.points_balance and not customer.credit_enabled and not customer.receipts.exists()


class StorefrontAlertsView(StorefrontMixin, APIView):
    """A guest's own alerts from this restaurant."""

    permission_classes = [permissions.IsAuthenticated]

    def mine(self, request):
        alerts = Notification.objects.filter(restaurant=self.restaurant(), user=request.user, kind__in=CUSTOMER)
        return with_read(alerts, request.user).order_by("-created_at")

    def get(self, request, slug):
        return Response(NotificationSerializer(self.mine(request)[:40], many=True).data)

    def post(self, request, slug):
        mark_read(self.mine(request).filter(seen=False), request.user)
        return Response({"ok": True})


class StorefrontAlertChoiceView(StorefrontMixin, AlertChoiceView):
    permission_classes = [permissions.IsAuthenticated]
    app = PushDevice.App.CUSTOMER

    def kinds(self, request):
        return CUSTOMER

    def place(self, request):
        return self.restaurant()


class StorefrontDeviceView(StorefrontMixin, DeviceView):
    permission_classes = [permissions.IsAuthenticated]
    app = PushDevice.App.CUSTOMER

    def place(self, request):
        return self.restaurant()


class GuestRegisterSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    phone = serializers.RegexField(r"^\+?[\d\s-]{10,16}$", error_messages={"invalid": "Enter a 10 digit mobile number"})
    email = serializers.EmailField()
    password = serializers.CharField(min_length=6, write_only=True)

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("This email already has an account. Log in instead.")
        return value.lower()

    def validate_phone(self, value):
        value = "".join(c for c in value if c.isdigit())[-10:]
        if User.objects.filter(phone__endswith=value).exists():
            raise serializers.ValidationError("This mobile number already has an account. Log in instead.")
        return value

    def validate_password(self, value):
        validate_password(value)
        return value


class StorefrontRegisterView(StorefrontMixin, APIView):
    """A new guest makes an account in the customer app."""

    throttle_classes = [LoginThrottle]

    def post(self, request, slug):
        restaurant = self.restaurant()
        ser = GuestRegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        with transaction.atomic():
            user = User.objects.create_user(
                email=data["email"],
                password=data["password"],
                phone=data["phone"],
                display_name=data["name"],
                user_kind="customer",
            )
            _customer_for_user(restaurant, user, create=True)
        return Response(issue_tokens(user), status=status.HTTP_201_CREATED)


class ContactThrottle(SimpleRateThrottle):
    scope = "contact"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": f"{view.kwargs['slug']}-{client_ip(request)}"}


class ContactSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerMessage
        fields = ("name", "phone", "email", "text")


class StorefrontContactView(StorefrontMixin, APIView):
    """A guest writes to the restaurant."""

    throttle_classes = [ContactThrottle]

    @transaction.atomic
    def post(self, request, slug):
        restaurant = self.restaurant()
        ser = ContactSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        message = ser.save(restaurant=restaurant)
        notify(restaurant, "customer_message", str(message), f"{message.phone}: {message.text[:200]}")
        return Response({"id": str(message.pk)}, status=status.HTTP_201_CREATED)


class StorefrontLoyaltyView(StorefrontMixin, APIView):
    """Public program + rewards catalog for the customer PWA (programs from shell)."""

    def get(self, request, slug):
        return Response(loyalty.catalogue(self.restaurant()))


class StorefrontLoyaltyMeView(StorefrontMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, slug):
        from apps.loyalty.models import LoyaltyLedger

        r = self.restaurant()
        customer = _customer_for_user(r, request.user)
        if not customer:
            return Response(
                {"points_balance": 0, "customer": None, "ledger": [], "rewards": [], "detail": "No customer profile yet"}
            )
        ledger = LoyaltyLedger.objects.filter(restaurant=r, customer=customer).order_by("-created_at")[:40]
        return Response(
            {
                "customer": {
                    "id": str(customer.id),
                    "name": customer.name,
                    "phone": customer.phone,
                    "source": customer.source,
                    "is_app_user": customer.is_app_user,
                },
                "points_balance": customer.points_balance,
                "rewards": loyalty.options(customer),
                "ledger": [
                    {
                        "id": str(e.id),
                        "kind": e.kind,
                        "points": e.points,
                        "balance_after": e.balance_after,
                        "note": e.note,
                        "reference": e.reference,
                        "created_at": e.created_at,
                    }
                    for e in ledger
                ],
            }
        )


class StorefrontLoyaltyRedeemView(StorefrontMixin, APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, slug):
        from apps.loyalty.models import Reward

        r = self.restaurant()
        customer = _customer_for_user(r, request.user)
        if not customer:
            return Response({"detail": "Customer profile not found"}, status=404)
        reward = Reward.objects.filter(restaurant=r, pk=request.data.get("reward"), is_active=True).first()
        if not reward:
            return Response({"detail": "Reward not found"}, status=404)
        redemption = loyalty.redeem_reward(customer=customer, reward=reward)
        customer.refresh_from_db()
        return Response(
            {
                "id": str(redemption.id),
                "points_spent": redemption.points_spent,
                "points_balance": customer.points_balance,
                "reward": reward.title,
            },
            status=201,
        )
