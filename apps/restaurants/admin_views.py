from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import BillingCoupon, CatalogModule, SetupRequest, UsageTransaction, Wallet, WalletTransaction
from apps.billing.services import apply_monthly_debit, apply_top_up, ensure_default_coupons, redeem_coupon
from apps.common.audit import log_action
from apps.common.permissions import IsPlatformAdmin
from apps.restaurants.models import Restaurant, RestaurantMembership
from apps.restaurants.serializers import CatalogModuleSerializer, RestaurantSerializer

User = get_user_model()


def _serialize_coupon(c: BillingCoupon) -> dict:
    return {
        "id": str(c.id),
        "code": c.code,
        "name": c.name,
        "kind": c.kind,
        "fixed_amount": c.fixed_amount,
        "months": c.months,
        "max_redemptions": c.max_redemptions,
        "redemptions": c.redemptions.count(),
        "per_restaurant_once": c.per_restaurant_once,
        "is_active": c.is_active,
        "starts_at": c.starts_at,
        "ends_at": c.ends_at,
        "auto_apply_on_provision": c.auto_apply_on_provision,
        "created_at": c.created_at,
    }


class AdminRestaurantList(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        qs = Restaurant.objects.all()
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(account_status=status_filter)
        return Response(RestaurantSerializer(qs[:200], many=True, context={"request": request}).data)


class AdminWalletList(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        data = []
        for w in Wallet.objects.select_related("restaurant"):
            data.append(
                {
                    "restaurant_id": str(w.restaurant_id),
                    "restaurant": w.restaurant.name,
                    "balance": w.balance,
                    "status": w.restaurant.account_status,
                    "outstanding": w.restaurant.outstanding_amount,
                    "grace_months_used": w.restaurant.grace_months_used,
                }
            )
        return Response(data)


class AdminWalletGrant(APIView):
    permission_classes = [IsPlatformAdmin]

    def post(self, request):
        restaurant_id = request.data.get("restaurant_id")
        try:
            amount = Decimal(str(request.data.get("amount") or 0))
        except Exception:
            return Response({"detail": "Invalid amount"}, status=400)
        note = (request.data.get("note") or "").strip()
        if not restaurant_id:
            return Response({"detail": "restaurant_id required"}, status=400)
        if amount <= 0:
            return Response({"detail": "amount must be positive"}, status=400)
        restaurant = Restaurant.objects.filter(pk=restaurant_id).first()
        if not restaurant:
            return Response({"detail": "Restaurant not found"}, status=404)
        desc = note or f"Admin credit grant by {getattr(request.user, 'email', 'admin')}"
        wallet = apply_top_up(
            restaurant,
            amount,
            method="Admin grant",
            description=desc,
            entry_type=WalletTransaction.Type.ADJUSTMENT,
        )
        log_action(request, "wallet.admin_grant", wallet, {"amount": str(amount), "note": note})
        return Response(
            {
                "restaurant_id": str(restaurant.id),
                "balance": wallet.balance,
                "amount": amount,
            }
        )


class AdminUsageList(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        qs = UsageTransaction.objects.select_related("restaurant").prefetch_related("lines")[:200]
        return Response(
            [
                {
                    "id": str(u.id),
                    "restaurant": u.restaurant.name,
                    "period": u.period,
                    "total": u.total,
                    "debited": u.debited,
                    "outstanding": u.outstanding,
                    "status": u.status,
                }
                for u in qs
            ]
        )


class AdminUsers(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        users = User.objects.all()[:200]
        return Response(
            [
                {
                    "id": str(u.id),
                    "email": u.email,
                    "name": u.name,
                    "kind": u.user_kind,
                    "is_active": u.is_active,
                }
                for u in users
            ]
        )


class AdminLeads(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        return Response(
            [
                {
                    "id": str(l.id),
                    "restaurant_name": l.restaurant_name,
                    "owner_name": l.owner_name,
                    "email": l.email,
                    "phone": l.phone,
                    "monthly_total": l.monthly_total,
                    "modules": l.module_codes,
                    "kind": l.kind,
                    "created_at": l.created_at,
                }
                for l in SetupRequest.objects.all()[:200]
            ]
        )


class AdminCatalog(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        return Response(CatalogModuleSerializer(CatalogModule.objects.all(), many=True).data)

    def patch(self, request):
        code = request.data.get("code")
        mod = CatalogModule.objects.filter(code=code).first()
        if not mod:
            return Response({"detail": "Unknown module"}, status=404)
        if "monthly_price" in request.data:
            mod.monthly_price = request.data["monthly_price"]
        if "is_active" in request.data:
            mod.is_active = bool(request.data["is_active"])
        if "name" in request.data:
            mod.name = request.data["name"]
        mod.save()
        return Response(CatalogModuleSerializer(mod).data)


class AdminRunDebits(APIView):
    permission_classes = [IsPlatformAdmin]

    def post(self, request):
        count = 0
        for restaurant in Restaurant.objects.filter(is_archived=False):
            apply_monthly_debit(restaurant)
            count += 1
        return Response({"ran": count})


class AdminCouponList(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        ensure_default_coupons()
        qs = BillingCoupon.objects.prefetch_related("redemptions").order_by("-created_at")
        return Response([_serialize_coupon(c) for c in qs])

    def post(self, request):
        code = (request.data.get("code") or "").strip().upper()
        if not code:
            return Response({"detail": "code required"}, status=400)
        if BillingCoupon.objects.filter(code__iexact=code).exists():
            return Response({"detail": "Coupon code already exists"}, status=400)
        kind = request.data.get("kind") or BillingCoupon.Kind.MONTHS_OF_ENABLED
        if kind not in BillingCoupon.Kind.values:
            return Response({"detail": "Invalid kind"}, status=400)
        try:
            fixed_amount = Decimal(str(request.data.get("fixed_amount") or 0))
        except Exception:
            return Response({"detail": "Invalid fixed_amount"}, status=400)
        months = int(request.data.get("months") or 1)
        max_redemptions = request.data.get("max_redemptions", None)
        if max_redemptions in ("", None):
            max_redemptions = None
        else:
            max_redemptions = int(max_redemptions)
        auto_apply = bool(request.data.get("auto_apply_on_provision"))
        coupon = BillingCoupon.objects.create(
            code=code,
            name=request.data.get("name") or code,
            kind=kind,
            fixed_amount=fixed_amount,
            months=max(1, months),
            max_redemptions=max_redemptions,
            per_restaurant_once=bool(request.data.get("per_restaurant_once", True)),
            is_active=bool(request.data.get("is_active", True)),
            auto_apply_on_provision=auto_apply,
        )
        if auto_apply:
            BillingCoupon.objects.filter(auto_apply_on_provision=True).exclude(pk=coupon.pk).update(
                auto_apply_on_provision=False
            )
        log_action(request, "coupon.created", coupon, {"code": coupon.code})
        return Response(_serialize_coupon(coupon), status=201)


class AdminCouponDetail(APIView):
    permission_classes = [IsPlatformAdmin]

    def patch(self, request, code):
        coupon = BillingCoupon.objects.filter(code__iexact=code).first()
        if not coupon:
            return Response({"detail": "Not found"}, status=404)
        data = request.data
        if "name" in data:
            coupon.name = data.get("name") or coupon.name
        if "kind" in data and data["kind"] in BillingCoupon.Kind.values:
            coupon.kind = data["kind"]
        if "fixed_amount" in data:
            coupon.fixed_amount = Decimal(str(data.get("fixed_amount") or 0))
        if "months" in data:
            coupon.months = max(1, int(data.get("months") or 1))
        if "max_redemptions" in data:
            val = data.get("max_redemptions")
            coupon.max_redemptions = None if val in ("", None) else int(val)
        if "per_restaurant_once" in data:
            coupon.per_restaurant_once = bool(data["per_restaurant_once"])
        if "is_active" in data:
            coupon.is_active = bool(data["is_active"])
        if "auto_apply_on_provision" in data:
            coupon.auto_apply_on_provision = bool(data["auto_apply_on_provision"])
            if coupon.auto_apply_on_provision:
                BillingCoupon.objects.filter(auto_apply_on_provision=True).exclude(pk=coupon.pk).update(
                    auto_apply_on_provision=False
                )
        if "starts_at" in data:
            coupon.starts_at = data.get("starts_at") or None
        if "ends_at" in data:
            coupon.ends_at = data.get("ends_at") or None
        coupon.save()
        log_action(request, "coupon.updated", coupon, {"code": coupon.code})
        return Response(_serialize_coupon(coupon))


class AdminCouponRedeem(APIView):
    permission_classes = [IsPlatformAdmin]

    def post(self, request):
        restaurant_id = request.data.get("restaurant_id")
        code = request.data.get("code") or ""
        if not restaurant_id:
            return Response({"detail": "restaurant_id required"}, status=400)
        restaurant = Restaurant.objects.filter(pk=restaurant_id).first()
        if not restaurant:
            return Response({"detail": "Restaurant not found"}, status=404)
        try:
            result = redeem_coupon(restaurant, code, user=request.user)
        except DjangoValidationError as exc:
            msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
            return Response({"detail": msg}, status=400)
        log_action(
            request,
            "wallet.coupon_admin",
            result["wallet"],
            {"code": result["coupon"].code, "amount": str(result["amount"])},
        )
        return Response(
            {
                "restaurant_id": str(restaurant.id),
                "code": result["coupon"].code,
                "amount": result["amount"],
                "balance": result["wallet"].balance,
            }
        )
