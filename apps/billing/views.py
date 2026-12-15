import hmac
import hashlib
import json
import logging
import uuid
from decimal import Decimal

from django.conf import settings
from rest_framework import permissions, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from django.core.exceptions import ValidationError as DjangoValidationError

from apps.billing.models import CatalogModule, RazorpayOrder, SetupRequest, UsageTransaction, Wallet, WalletTransaction
from apps.billing.services import (
    apply_monthly_debit,
    apply_top_up,
    ensure_catalog_and_roles,
    fulfill_setup_request,
    monthly_usage_total,
    redeem_coupon,
)
from apps.common.audit import log_action
from apps.common.email import send_templated_email
from apps.common.permissions import HasRestaurantPermission, IsPlatformAdmin
from apps.restaurants.serializers import CatalogModuleSerializer

logger = logging.getLogger(__name__)


class CatalogView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        qs = CatalogModule.objects.filter(is_active=True)
        return Response(CatalogModuleSerializer(qs, many=True).data)


class LeadView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        # Ensure module catalog exists so website codes (orders-pos, etc.) resolve.
        ensure_catalog_and_roles()
        raw = request.data.get("module_codes") or request.data.get("modules") or []
        if isinstance(raw, str):
            raw = [c.strip() for c in raw.split(",") if c.strip()]
        alias_map = {}
        for m in CatalogModule.objects.filter(is_active=True):
            alias_map[m.code] = m.code
            for alias in m.aliases or []:
                alias_map[str(alias)] = m.code
        # Extra website → catalog aliases
        for website_code, catalog_code in {
            "orders-pos": "orders",
            "online-ordering": "online",
            "multi-branch": "multi_branch",
            "custom-website": "custom_storefront",
        }.items():
            alias_map.setdefault(website_code, catalog_code)

        resolved = []
        for c in raw:
            code = alias_map.get(c, c)
            if code not in resolved:
                resolved.append(code)
        mods = list(CatalogModule.objects.filter(code__in=resolved, is_active=True))
        total = sum((m.monthly_price for m in mods), Decimal("0"))
        # Prefer catalog codes when known; otherwise keep the submitted codes.
        module_codes = [m.code for m in mods] if mods else list(resolved)

        lead = SetupRequest.objects.create(
            restaurant_name=request.data.get("restaurant_name") or request.data.get("restaurant") or "",
            owner_name=request.data.get("owner_name") or request.data.get("name") or "",
            phone=request.data.get("phone") or "",
            email=request.data.get("email") or "unknown@example.com",
            city=request.data.get("city") or "",
            message=request.data.get("message") or "",
            module_codes=module_codes,
            monthly_total=total,
            restaurant_type=request.data.get("restaurant_type") or "",
            kind=request.data.get("kind") or "setup",
        )

        provision = None
        if lead.kind == "setup":
            try:
                # Invite email is the customer-facing mail (magic link + welcome credit).
                provision = fulfill_setup_request(lead, mods=mods, send_invite=True)
            except Exception:
                logger.exception("Failed to provision workspace for lead %s", lead.id)

        self._notify_lead(lead, mods, provision=provision)
        payload = {
            "id": str(lead.id),
            "monthly_total": lead.monthly_total,
            "modules": lead.module_codes,
        }
        if provision:
            payload["workspace"] = {
                "restaurant_id": str(provision["restaurant"].id),
                "wallet_balance": provision["wallet"].balance,
                "invite_sent": bool(provision.get("magic_link")),
            }
        return Response(payload, status=201)

    def _notify_lead(self, lead: SetupRequest, mods: list[CatalogModule], *, provision=None) -> None:
        notify_to = [
            e.strip()
            for e in str(getattr(settings, "LEADS_NOTIFY_EMAIL", "") or "").split(",")
            if e.strip()
        ]
        if not notify_to and settings.EMAIL_HOST_USER:
            notify_to = [settings.EMAIL_HOST_USER]

        kind_label = "Setup request" if lead.kind == "setup" else "Contact request"
        modules_ctx = (
            [{"name": m.name, "code": m.code, "price": m.monthly_price} for m in mods]
            or [{"name": c, "code": c, "price": "—"} for c in (lead.module_codes or [])]
        )
        admin_url = (getattr(settings, "FRONTEND_ADMIN_URL", None) or "").rstrip("/")
        invite_sent = bool(provision and provision.get("magic_link"))
        ctx = {
            "kind_label": kind_label,
            "restaurant_name": lead.restaurant_name,
            "owner_name": lead.owner_name,
            "name": lead.owner_name or "there",
            "email": lead.email,
            "phone": lead.phone,
            "city": lead.city,
            "restaurant_type": lead.restaurant_type,
            "monthly_total": lead.monthly_total,
            "modules": modules_ctx,
            "message": lead.message,
            "admin_url": admin_url,
            "invite_sent": invite_sent,
            "wallet_balance": provision["wallet"].balance if provision else None,
            "workspace_created": bool(provision and provision.get("created_restaurant")),
        }
        try:
            if notify_to:
                send_templated_email(
                    subject=f"[BiteMyBills] {kind_label}: {lead.restaurant_name or lead.owner_name or lead.email}",
                    to=notify_to,
                    template="lead_staff",
                    context={**ctx, "subject": kind_label},
                )
            # Setup leads get the invite/magic-link email from fulfill_setup_request.
            # Contact-only leads still get a confirmation.
            if (
                lead.kind != "setup"
                and lead.email
                and "@" in lead.email
                and lead.email != "unknown@example.com"
            ):
                send_templated_email(
                    subject="We received your BiteMyBills request",
                    to=[lead.email],
                    template="lead_confirm",
                    context={
                        **ctx,
                        "subject": "We received your BiteMyBills request",
                    },
                )
            elif lead.kind == "setup" and not invite_sent and lead.email and "@" in lead.email:
                # Provision failed — fall back to confirmation so the lead still hears from us.
                send_templated_email(
                    subject="We received your BiteMyBills request",
                    to=[lead.email],
                    template="lead_confirm",
                    context={
                        **ctx,
                        "subject": "We received your BiteMyBills request",
                    },
                )
        except Exception:
            logger.exception("Failed to send lead notification email for %s", lead.id)


class WalletView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"

    def get(self, request):
        wallet, _ = Wallet.objects.get_or_create(restaurant=request.restaurant)
        total, lines = monthly_usage_total(request.restaurant)
        txs = WalletTransaction.objects.filter(restaurant=request.restaurant)[:50]
        usage = UsageTransaction.objects.filter(restaurant=request.restaurant).prefetch_related("lines")[:24]
        return Response(
            {
                "balance": wallet.balance,
                "status": request.restaurant.account_status,
                "outstanding": request.restaurant.outstanding_amount,
                "grace_months_used": request.restaurant.grace_months_used,
                "grace_months_left": max(0, settings.GRACE_MONTHS - request.restaurant.grace_months_used),
                "monthly_usage": total,
                "usage_lines": [{"module": m.code, "label": label, "amount": amt} for m, label, amt in lines],
                "transactions": [
                    {
                        "id": str(t.id),
                        "type": t.entry_type,
                        "amount": t.amount,
                        "balance_after": t.balance_after,
                        "status": t.status,
                        "description": t.description,
                        "date": t.created_at,
                    }
                    for t in txs
                ],
                "usage": [
                    {
                        "id": str(u.id),
                        "period": u.period,
                        "total": u.total,
                        "debited": u.debited,
                        "outstanding": u.outstanding,
                        "status": u.status,
                        "lines": [{"label": l.label, "amount": l.amount} for l in u.lines.all()],
                    }
                    for u in usage
                ],
            }
        )


class WalletTopUpView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"
    permission_action = "Edit"

    def post(self, request):
        amount = Decimal(str(request.data.get("amount") or 0))
        if amount <= 0:
            return Response({"detail": "Invalid amount"}, status=400)
        if settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
            import razorpay

            client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
            order = client.order.create(
                {
                    "amount": int(amount * 100),
                    "currency": "INR",
                    "notes": {"restaurant_id": str(request.restaurant.id), "user_id": str(request.user.id)},
                }
            )
            RazorpayOrder.objects.create(
                restaurant=request.restaurant,
                user=request.user,
                amount=amount,
                razorpay_order_id=order["id"],
            )
            return Response({"order_id": order["id"], "amount": amount, "key_id": settings.RAZORPAY_KEY_ID})
        wallet = apply_top_up(request.restaurant, amount, method=request.data.get("method") or "Demo")
        log_action(request, "wallet.credited", wallet, {"amount": str(amount)})
        return Response({"balance": wallet.balance, "demo": True})


class WalletVerifyView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"

    def post(self, request):
        """Credit the wallet only after a Razorpay signature matches a local order.

        The client-supplied amount is ignored. The credited amount is the one stored
        when the Razorpay order was created for this restaurant.
        """
        payment_id = (request.data.get("razorpay_payment_id") or "").strip()
        order_id = (request.data.get("razorpay_order_id") or "").strip()
        signature = (request.data.get("razorpay_signature") or "").strip()
        if not payment_id or not order_id or not signature:
            return Response(
                {"detail": "razorpay_order_id, razorpay_payment_id and razorpay_signature are required"},
                status=400,
            )
        if not settings.RAZORPAY_KEY_SECRET:
            return Response({"detail": "Razorpay is not configured"}, status=503)
        local = RazorpayOrder.objects.filter(
            restaurant=request.restaurant, razorpay_order_id=order_id
        ).first()
        if local is None:
            return Response({"detail": "Unknown payment order"}, status=400)
        expected = hmac.new(
            settings.RAZORPAY_KEY_SECRET.encode(),
            f"{order_id}|{payment_id}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return Response({"detail": "Invalid payment signature"}, status=400)
        if WalletTransaction.objects.filter(razorpay_payment_id=payment_id).exists():
            wallet, _ = Wallet.objects.get_or_create(restaurant=request.restaurant)
            return Response({"balance": wallet.balance, "detail": "already credited"})
        wallet = apply_top_up(
            request.restaurant, local.amount, method="Razorpay", payment_id=payment_id
        )
        local.status = "paid"
        local.save(update_fields=["status"])
        log_action(request, "wallet.credited", wallet, {"payment_id": payment_id, "order_id": order_id})
        return Response({"balance": wallet.balance})


class RunUsageView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"
    permission_action = "Edit"

    def post(self, request):
        usage = apply_monthly_debit(request.restaurant)
        log_action(request, "wallet.debited", usage, {"total": str(usage.total)})
        return Response({"id": str(usage.id), "status": usage.status, "outstanding": usage.outstanding})


class CouponRedeemView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"
    permission_action = "Edit"

    def post(self, request):
        code = request.data.get("code") or ""
        try:
            result = redeem_coupon(request.restaurant, code, user=request.user)
        except DjangoValidationError as exc:
            msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
            return Response({"detail": msg}, status=400)
        log_action(
            request,
            "wallet.coupon",
            result["wallet"],
            {"code": result["coupon"].code, "amount": str(result["amount"])},
        )
        return Response(
            {
                "code": result["coupon"].code,
                "amount": result["amount"],
                "balance": result["wallet"].balance,
            }
        )


class RazorpayWebhookView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        secret = settings.RAZORPAY_WEBHOOK_SECRET
        payload = request.body
        sig = request.headers.get("X-Razorpay-Signature", "")
        # Fail closed: an empty secret must not accept unsigned payment events.
        if not secret:
            logger.warning("Razorpay webhook rejected: RAZORPAY_WEBHOOK_SECRET is not set")
            return Response({"detail": "Webhook secret is not configured"}, status=503)
        expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig or ""):
            return Response(status=400)
        data = json.loads(payload.decode() or "{}")
        entity = (data.get("payload") or {}).get("payment", {}).get("entity") or {}
        payment_id = entity.get("id")
        if not payment_id:
            return Response({"ok": True})
        if WalletTransaction.objects.filter(razorpay_payment_id=payment_id).exists():
            return Response({"ok": True})
        notes = entity.get("notes") or {}
        restaurant_id = notes.get("restaurant_id")
        if not restaurant_id:
            return Response({"ok": True})
        from apps.restaurants.models import Restaurant

        restaurant = Restaurant.objects.filter(pk=restaurant_id).first()
        if not restaurant:
            return Response({"ok": True})
        amount = Decimal(entity.get("amount", 0)) / Decimal("100")
        apply_top_up(restaurant, amount, method="Razorpay", payment_id=payment_id)
        return Response({"ok": True})
