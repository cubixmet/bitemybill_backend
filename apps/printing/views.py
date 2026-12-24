from pathlib import Path

from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.inventory.models import PurchaseOrder
from apps.menu.models import MenuCategory, MenuItem
from apps.orders.models import KitchenTicket, Order
from apps.printing import documents, services
from apps.printing.models import Printer, PrintHelper, PrintJob

HELPER_FILE = Path(__file__).parent / "helper" / "bitemybill_print.py"


def may(request, *grants) -> bool:
    membership = getattr(request, "membership", None)
    return membership is None or any(membership.has_permission(scope, act) for scope, act in grants)


class HelperSerializer(serializers.ModelSerializer):
    class Meta:
        model = PrintHelper
        fields = ("id", "name", "online", "last_seen_at", "system", "queues", "created_at")
        read_only_fields = ("last_seen_at", "system", "queues")


class HelperViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "settings"
    queryset = PrintHelper.objects.all()
    serializer_class = HelperSerializer

    def get_permissions(self):
        # Managers may change settings, which here includes adding and removing.
        self.permission_action = "View" if self.request.method in ("GET", "HEAD", "OPTIONS") else "Edit"
        return super().get_permissions()

    def create(self, request, *args, **kwargs):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        helper, key = services.new_helper(request.restaurant, ser.validated_data["name"], request.user)
        return Response({**self.get_serializer(helper).data, "key": key}, status=201)


class PrinterSerializer(serializers.ModelSerializer):
    copies = serializers.IntegerField(min_value=1, max_value=5, required=False)
    port = serializers.IntegerField(min_value=1, max_value=65535, required=False)
    categories = serializers.PrimaryKeyRelatedField(many=True, queryset=MenuCategory.objects.all(), required=False)
    items = serializers.PrimaryKeyRelatedField(many=True, queryset=MenuItem.objects.all(), required=False)
    stations = serializers.ListField(child=serializers.CharField(max_length=40), required=False)
    needs_helper = serializers.BooleanField(read_only=True)
    ready = serializers.SerializerMethodField()

    class Meta:
        model = Printer
        fields = (
            "id", "name", "purpose", "connection", "paper", "host", "port", "queue", "helper", "stations",
            "categories", "items",
            "copies", "large_text", "cut", "auto_print", "is_active", "needs_helper", "ready",
        )  # fmt: skip

    def get_ready(self, printer) -> bool:
        if not printer.needs_helper:
            return True
        if printer.helper:
            return printer.helper.online
        return any(helper.online for helper in self.context["helpers"])

    def validate(self, attrs):
        def value(name):
            return attrs.get(name, getattr(self.instance, name, None))

        connection = value("connection") or Printer.Connection.WINDOW
        if connection == Printer.Connection.NETWORK and not value("host"):
            raise serializers.ValidationError({"host": "Enter the printer's address, such as 192.168.1.50"})
        if connection == Printer.Connection.COMPUTER and not (value("queue") and value("helper")):
            raise serializers.ValidationError({"queue": "Choose the computer and the printer installed on it"})
        if connection != Printer.Connection.WINDOW and value("paper") == Printer.Paper.A4:
            raise serializers.ValidationError({"paper": "A4 printers work through the print window"})
        return attrs


class PrinterViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_action = None
    queryset = Printer.objects.select_related("helper").prefetch_related("items", "categories")
    serializer_class = PrinterSerializer

    def get_permissions(self):
        reading = self.request.method in ("GET", "HEAD", "OPTIONS")
        # Whoever prints has to see the printers. Only those who manage settings change them.
        self.permission_scope = None if reading else "settings"
        self.permission_action = None if reading else "Edit"
        return super().get_permissions()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["helpers"] = list(PrintHelper.objects.filter(restaurant=getattr(self.request, "restaurant", None)))
        return context

    @action(detail=False)
    def stations(self, request):
        """The kitchen stations used on the menu."""
        found = MenuItem.objects.filter(restaurant=request.restaurant).exclude(station="")
        return Response(sorted(set(found.values_list("station", flat=True))))

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        return Response(job_reply(services.print_test(self.get_object(), user=request.user), True), status=201)


class JobSerializer(serializers.ModelSerializer):
    requested_by = serializers.CharField(source="created_by.name", default="", read_only=True)
    order_number = serializers.CharField(source="order.number", default="", read_only=True)

    class Meta:
        model = PrintJob
        fields = (
            "id", "kind", "status", "printer", "printer_name", "order", "order_number", "ticket", "title",
            "copy_number", "error", "requested_by", "created_at", "finished_at",
        )  # fmt: skip


def job_reply(job, made) -> dict:
    """`page` is only for the device that asked, and only the first time, so nothing opens twice."""
    data = {**JobSerializer(job).data, "made": made}
    if made and job.status == PrintJob.Status.SHOWN:
        usual = Printer.Paper.A4 if job.kind == PrintJob.Kind.PURCHASE else Printer.Paper.MM80
        paper = job.printer.paper if job.printer else usual
        copies = job.printer.copies if job.printer else 1
        html = documents.as_html(documents.with_picture(job.document, job.restaurant), paper)
        data["page"] = {
            "html": "<div style='break-after:page'></div>".join([html] * copies),
            "css": documents.page_css(paper),
        }
    return data


class AskSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["kot", "bill", "purchase"])
    order = serializers.UUIDField(required=False)
    ticket = serializers.UUIDField(required=False)
    purchase = serializers.UUIDField(required=False)
    printer = serializers.UUIDField(required=False, allow_null=True)
    auto = serializers.BooleanField(default=False)
    again = serializers.BooleanField(default=False)
    request_id = serializers.UUIDField(required=False)


class JobView(APIView):
    """The last prints, and a place to ask for one."""

    permission_classes = [HasRestaurantPermission]

    def get(self, request):
        jobs = PrintJob.objects.filter(restaurant=request.restaurant).select_related("created_by", "order")
        if request.query_params.get("order"):
            jobs = jobs.filter(order=AskSerializer().fields["order"].run_validation(request.query_params["order"]))
        if request.query_params.get("failed") == "1":
            jobs = jobs.filter(status=PrintJob.Status.FAILED)
        if not may(request, ("orders", "View"), ("kitchen", "View")):
            jobs = jobs.filter(created_by=request.user)
        return Response(JobSerializer(jobs[:60], many=True).data)

    def post(self, request):
        ser = AskSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data, shop = ser.validated_data, request.restaurant
        kind, grants = data["kind"], {
            "kot": [("orders", "Print"), ("kitchen", "Print"), ("pos", "Print")],
            "bill": [("billing", "Print"), ("orders", "Print"), ("pos", "Print")],
            "purchase": [("procurement", "Print")],
        }
        if not may(request, *grants[kind]):
            raise PermissionDenied("Your role cannot print this")
        options = {"again": data["again"], "auto": data["auto"], "request_id": data.get("request_id"), "user": request.user}
        if data.get("printer"):
            purpose = Printer.Purpose.KITCHEN if kind == "kot" else Printer.Purpose.BILL
            options["printer"] = get_object_or_404(Printer, pk=data["printer"], restaurant=shop, purpose=purpose, is_active=True)
        if kind == "purchase":
            orders = PurchaseOrder.objects.select_related("supplier", "restaurant__settings").prefetch_related("lines__item__unit")
            purchase = get_object_or_404(orders, pk=data.get("purchase"), restaurant=shop)
            made = services.print_purchase(purchase, request_id=data.get("request_id"), user=request.user)
        elif kind == "bill":
            orders = Order.objects.select_related("table", "restaurant__settings").prefetch_related("items__modifiers", "payments")
            made = services.print_bill(get_object_or_404(orders, pk=data.get("order"), restaurant=shop), **options)
        else:
            tickets = KitchenTicket.objects.filter(restaurant=shop).select_related("order__table", "restaurant")
            if data.get("ticket"):
                tickets = tickets.filter(pk=data["ticket"])
            elif data.get("order"):
                tickets = tickets.filter(order=data["order"])
            else:
                raise ValidationError({"order": "Choose an order"})
            tickets = list(tickets.order_by("created_at"))
            if not tickets:
                raise ValidationError({"detail": "Nothing was sent to the kitchen yet"})
            # A second round has a ticket of its own. Each has its own key, so only the new one prints.
            made = [row for ticket in tickets for row in services.print_ticket(ticket, **options)]
        return Response({"jobs": [job_reply(job, is_new) for job, is_new in made]}, status=201)


class JobRetryView(APIView):
    permission_classes = [HasRestaurantPermission]

    def post(self, request, pk):
        job = get_object_or_404(PrintJob, pk=pk, restaurant=request.restaurant)
        if not may(request, ("orders", "Print"), ("kitchen", "Print"), ("pos", "Print"), ("settings", "Edit")):
            raise PermissionDenied("Your role cannot print this")
        try:
            return Response(job_reply(services.retry(job), False))
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc


class HelperFileView(APIView):
    """The print helper itself. It holds no secrets: the key is typed in on the shop computer."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return FileResponse(HELPER_FILE.open("rb"), as_attachment=True, filename=HELPER_FILE.name)


# ---- called by the print helper, with its own key and no login ----


class _HelperView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def helper(self, request) -> PrintHelper:
        key = request.headers.get("X-Print-Key") or ""
        helper = PrintHelper.objects.select_related("restaurant").filter(key_hash=services.hash_key(key)).first()
        if not key or helper is None or helper.restaurant.is_archived:
            raise AuthenticationFailed("This print helper is not known. Make a new key in Printers.")
        return helper


class HelperHelloView(_HelperView):
    class Hello(serializers.Serializer):
        system = serializers.CharField(max_length=80, allow_blank=True, default="")
        queues = serializers.ListField(child=serializers.CharField(max_length=160), max_length=50, default=list)

    def post(self, request):
        helper = self.helper(request)
        ser = self.Hello(data=request.data)
        ser.is_valid(raise_exception=True)
        helper.system, helper.queues = ser.validated_data["system"], ser.validated_data["queues"]
        helper.last_seen_at = timezone.now()
        helper.save(update_fields=["system", "queues", "last_seen_at", "updated_at"])
        return Response({"restaurant": helper.restaurant.name, "name": helper.name})


class HelperNextView(_HelperView):
    def post(self, request):
        helper = self.helper(request)
        PrintHelper.objects.filter(pk=helper.pk).update(last_seen_at=timezone.now())
        job = services.next_job(helper)
        if job is None:
            return Response({"job": None})
        printer = job.printer
        return Response(
            {
                "job": {
                    "id": str(job.pk),
                    "title": job.title,
                    "rows": documents.with_picture(job.document, helper.restaurant)["rows"],
                    "paper": printer.paper,
                    "copies": printer.copies,
                    "cut": printer.cut,
                    "connection": printer.connection,
                    "host": printer.host,
                    "port": printer.port,
                    "queue": printer.queue,
                }
            }
        )


class HelperDoneView(_HelperView):
    def post(self, request, pk):
        helper = self.helper(request)
        job = get_object_or_404(PrintJob.objects.select_related("restaurant"), pk=pk, claimed_by=helper)
        services.finish(job, ok=bool(request.data.get("ok")), error=str(request.data.get("error") or ""))
        return Response({"ok": True})
