from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounting import books
from apps.accounting.forms import MONEY_FIELDS, MoneyForm, period, read_form, read_request_id
from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.staff.advances import (
    advances_owed,
    payroll_report,
    record_advance,
    staff_statement,
    undo_advance,
)
from apps.staff.clock import (
    clock_in,
    clock_out,
    fix_mark,
    needs_location,
    open_punch,
    pay_is_settled,
    read_point,
    set_times,
)
from apps.staff.models import Attendance, ClockPunch, DailyWageSettlement, PayrollRun, Payslip, StaffAdvance, StaffProfile
from apps.staff.services import (
    approve_wages,
    check_slip,
    create_manual_wage,
    generate_daily_wages,
    generate_monthly_payroll,
    parse_day,
    parse_period,
    settle_daily_wage,
    settle_payslip,
)


class StaffSerializer(serializers.ModelSerializer):
    class Meta:
        model = StaffProfile
        fields = (
            "id",
            "user",
            "name",
            "phone",
            "email",
            "role_title",
            "wage_type",
            "wage_amount",
            "joined_on",
            "is_active",
        )

    def validate_user(self, user):
        """The login this person clocks in with. It must work here, and belong to one person."""
        if user is None:
            return user
        restaurant = self.context["request"].restaurant
        if not user.memberships.filter(restaurant=restaurant).exists():
            raise serializers.ValidationError("This login does not belong to this restaurant")
        others = StaffProfile.objects.filter(restaurant=restaurant, user=user, deleted_at__isnull=True)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if other := others.first():
            raise serializers.ValidationError(f"This login is already used by {other.name}")
        return user


class PunchSerializer(serializers.ModelSerializer):
    by = serializers.CharField(source="by.name", read_only=True, default="")

    class Meta:
        model = ClockPunch
        fields = ("id", "in_at", "in_distance_m", "out_at", "out_distance_m", "by", "note")


class AttendanceSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name", read_only=True)
    hours = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)
    punches = PunchSerializer(many=True, read_only=True)

    class Meta:
        model = Attendance
        fields = (
            "id",
            "staff",
            "staff_name",
            "date",
            "mark",
            "note",
            "latitude",
            "longitude",
            "check_in_at",
            "check_out_at",
            "distance_m",
            "hours",
            "punches",
        )
        # Times come from clocking in and out, or from a correction with a reason.
        read_only_fields = ("latitude", "longitude", "check_in_at", "check_out_at", "distance_m")


class WageSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name", read_only=True)
    pending_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = DailyWageSettlement
        fields = (
            "id",
            "staff",
            "staff_name",
            "date",
            "amount",
            "approved",
            "source",
            "days",
            "hours",
            "payment_status",
            "amount_paid",
            "pending_amount",
        )


class PayslipSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name", read_only=True)
    pending_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = Payslip
        fields = (
            "id",
            "staff",
            "staff_name",
            "gross",
            "deductions",
            "net",
            "allowance",
            "overtime",
            "bonus",
            "advance",
            "wage_basis",
            "days_worked",
            "hours_worked",
            "source",
            "payment_status",
            "amount_paid",
            "pending_amount",
        )


class PayrollSerializer(serializers.ModelSerializer):
    slips = PayslipSerializer(many=True, read_only=True)
    pending_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = PayrollRun
        fields = (
            "id",
            "period",
            "status",
            "total",
            "amount_paid",
            "pending_amount",
            "source",
            "notes",
            "slips",
            "created_at",
        )


class StaffViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "staff"
    queryset = StaffProfile.objects.all()
    serializer_class = StaffSerializer
    search_fields = ["name", "phone"]

    @action(detail=False, methods=["get"])
    def logins(self, request):
        """The logins of this restaurant, to choose which one a person clocks in with."""
        members = request.restaurant.memberships.select_related("user", "role").order_by("user__display_name", "user__email")
        return Response(
            [{"id": str(m.user_id), "name": m.user.name or m.user.email, "role": m.role.name} for m in members if m.user.is_active]
        )

    def perform_destroy(self, instance):
        """Someone who was ever paid is hidden, not erased, so old pay records stay."""
        if instance.daily_wages.exists() or instance.payslip_set.exists() or instance.advances.exists():
            instance.deleted_at = timezone.now()
            instance.is_active = False
            instance.save(update_fields=["deleted_at", "is_active", "updated_at"])
        else:
            instance.delete()


class AdvanceForm(MoneyForm):
    staff = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=StaffAdvance.Kind.choices, required=False)


class AdvanceSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source="staff.name", read_only=True)

    class Meta:
        model = StaffAdvance
        fields = (*MONEY_FIELDS, "staff", "staff_name", "kind")


class AdvanceViewSet(TenantModelViewSet):
    """Money given to staff before it was earned. Pay screens take it back."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "payroll"
    queryset = StaffAdvance.objects.select_related("staff")
    serializer_class = AdvanceSerializer
    filterset_fields = ["staff", "kind"]
    http_method_names = ["get", "post", "delete", "head", "options"]

    def create(self, request, *args, **kwargs):
        data = read_form(AdvanceForm, request)
        staff = StaffProfile.objects.filter(restaurant=request.restaurant, pk=data.pop("staff")).first()
        if staff is None:
            raise serializers.ValidationError({"staff": "Choose a staff member"})
        with friendly_errors():
            advance = record_advance(staff, data, user=request.user)
        log_action(request, "staff.advance", staff, {"kind": advance.kind, "amount": str(advance.amount)})
        return Response(AdvanceSerializer(advance).data, status=201)

    def perform_destroy(self, instance):
        log_action(self.request, "staff.advance_undone", instance.staff, {"amount": str(instance.amount)})
        with friendly_errors():
            undo_advance(instance, user=self.request.user)

    @action(detail=False, methods=["get"])
    def balances(self, request):
        """Advance still to be taken from each person's pay."""
        return Response({str(person): amount for person, amount in advances_owed(request.restaurant).items()})


class TimesForm(serializers.Serializer):
    check_in_at = serializers.DateTimeField()
    check_out_at = serializers.DateTimeField(required=False, allow_null=True)
    reason = serializers.CharField(max_length=255, error_messages={"blank": "Say why the times are changed"})


def _clock(moment) -> str:
    return f"{timezone.localtime(moment):%I:%M %p}" if moment else "none"


class AttendanceViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "staff"
    queryset = Attendance.objects.select_related("staff").prefetch_related("punches__by")
    serializer_class = AttendanceSerializer
    filterset_fields = ["date", "staff", "mark"]

    def perform_create(self, serializer):
        super().perform_create(serializer)
        fix_mark(serializer.instance)

    def perform_update(self, serializer):
        super().perform_update(serializer)
        if "mark" in serializer.validated_data:
            fix_mark(serializer.instance)

    def _mine(self):
        """The staff record of the person who is signed in."""
        return StaffProfile.objects.filter(
            restaurant=self.request.restaurant, user=self.request.user, deleted_at__isnull=True, is_active=True
        ).first()

    def _own_record(self):
        staff = self._mine()
        if staff is None:
            raise serializers.ValidationError(
                {"detail": "Your login is not linked to a staff record. Ask a manager to link it in Staff"}
            )
        return staff

    def _answer(self, record, status=200):
        record = self.get_queryset().get(pk=record.pk)
        return Response({**AttendanceSerializer(record).data, "wage_approved": pay_is_settled(record)}, status=status)

    def _log_clock(self, way, record, point):
        log_action(
            self.request,
            f"attendance.{way}",
            record,
            {
                "distance_m": point["distance_m"],
                "by_themselves": record.staff.user_id == self.request.user.pk,
                **({"hours": record.hours} if way == "clock_out" else {}),
            },
        )

    # Everyone may clock themselves in and out, whatever their role.
    @action(detail=False, methods=["get"], permission_scope=None)
    def me(self, request):
        staff = self._mine()
        settings = getattr(request.restaurant, "settings", None)
        rows = self.get_queryset().filter(staff=staff).order_by("-date")[:31] if staff else []
        running = open_punch(staff) if staff else None
        return Response(
            {
                "staff": {"id": str(staff.pk), "name": staff.name} if staff else None,
                "clocked_in_at": running.in_at if running else None,
                "needs_location": needs_location(request.restaurant),
                "radius_m": settings.login_radius_m if settings else None,
                "days": AttendanceSerializer(rows, many=True).data,
            }
        )

    @action(detail=False, methods=["post"], permission_scope=None)
    def clock_in(self, request):
        staff = self._own_record()
        point = read_point(request.restaurant, request.data)
        record = clock_in(staff, point)
        self._log_clock("clock_in", record, point)
        return self._answer(record, 201)

    @action(detail=False, methods=["post"], permission_scope=None)
    def clock_out(self, request):
        staff = self._own_record()
        point = read_point(request.restaurant, request.data)
        record = clock_out(staff, point)
        self._log_clock("clock_out", record, point)
        return self._answer(record)

    # For someone else, by a person who manages attendance.
    @action(detail=False, methods=["post"])
    def check_in(self, request):
        if not request.data.get("staff"):
            return Response({"detail": "staff is required"}, status=400)
        staff = StaffProfile.objects.filter(restaurant=request.restaurant, pk=request.data["staff"]).first()
        if not staff:
            return Response({"detail": "Staff not found"}, status=404)
        mark = request.data.get("mark") or None
        if mark and mark not in Attendance.Mark.values:
            return Response({"detail": "Choose a mark from the list"}, status=400)
        point = read_point(request.restaurant, request.data)
        record = clock_in(
            staff,
            point,
            by=request.user,
            day=parse_day(request.data.get("date")),
            mark=mark,
            note=(request.data.get("note") or "")[:255],
        )
        self._log_clock("clock_in", record, point)
        return self._answer(record, 201)

    @action(detail=True, methods=["post"])
    def check_out(self, request, pk=None):
        record = self.get_object()
        point = read_point(request.restaurant, request.data)
        record = clock_out(record.staff, point, by=request.user)
        self._log_clock("clock_out", record, point)
        return self._answer(record)

    @action(detail=True, methods=["post"], permission_action="Edit")
    def set_times(self, request, pk=None):
        """Correct a day's times. The reason is kept."""
        record = self.get_object()
        form = TimesForm(data=request.data)
        form.is_valid(raise_exception=True)
        before = [record.check_in_at, record.check_out_at]
        data = form.validated_data
        record = set_times(record, data["check_in_at"], data.get("check_out_at"), reason=data["reason"], by=request.user)
        log_action(
            request,
            "attendance.times_changed",
            record,
            {
                "reason": data["reason"],
                "date": record.date,
                "clock_in": [_clock(before[0]), _clock(record.check_in_at)],
                "clock_out": [_clock(before[1]), _clock(record.check_out_at)],
            },
        )
        return self._answer(record)


class WageViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "payroll"
    queryset = DailyWageSettlement.objects.select_related("staff")
    serializer_class = WageSerializer
    filterset_fields = ["date", "staff", "approved", "source"]
    # Changes go through approve and settle, so every payment leaves a record.
    http_method_names = ["get", "post", "delete", "head", "options"]

    def perform_destroy(self, instance):
        if instance.amount_paid > 0:
            raise serializers.ValidationError({"detail": "This wage has payments, so it cannot be deleted"})
        with transaction.atomic():
            books.unpost("dailywage", instance, self.request.user)
            instance.delete()

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        obj = self.get_object()
        approve_wages(DailyWageSettlement.objects.filter(pk=obj.pk), request.user)
        obj.refresh_from_db()
        log_action(request, "wage.approved", obj.staff, {"amount": obj.amount, "date": obj.date})
        return Response(WageSerializer(obj).data)

    @action(detail=False, methods=["post"])
    def approve_all(self, request):
        updated = approve_wages(self.get_queryset(), request.user)
        log_action(request, "wage.approved_all", None, {"wages": updated})
        return Response({"approved": updated})

    @action(detail=True, methods=["post"])
    def settle(self, request, pk=None):
        """Record full or partial payment against an approved daily wage."""
        obj = self.get_object()
        try:
            amount = Decimal(str(request.data.get("amount") if request.data.get("amount") is not None else obj.pending_amount))
            wage = settle_daily_wage(
                restaurant=request.restaurant,
                wage=obj,
                amount=amount,
                method=request.data.get("method") or "Cash",
                note=request.data.get("note") or "",
                user=request.user,
                from_advance=bool(request.data.get("from_advance")),
                request_id=read_request_id(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "wage.settled", wage, {"amount": str(amount)})
        return Response(WageSerializer(wage).data)

    @action(detail=False, methods=["post"])
    def generate(self, request):
        """Auto-generate daily wages from today's (or given) attendance."""
        day = parse_day(request.data.get("date"))
        created = generate_daily_wages(restaurant=request.restaurant, day=day)
        log_action(request, "wage.generated", None, {"date": day, "wages": len(created)})
        return Response(
            {"created": len(created), "date": str(day), "items": WageSerializer(created, many=True).data}
        )

    def create(self, request, *args, **kwargs):
        staff_id = request.data.get("staff")
        amount = request.data.get("amount")
        if not staff_id or amount is None:
            return Response({"detail": "staff and amount are required"}, status=400)
        staff = StaffProfile.objects.filter(restaurant=request.restaurant, pk=staff_id).first()
        if not staff:
            return Response({"detail": "Staff not found"}, status=404)
        try:
            obj = create_manual_wage(
                restaurant=request.restaurant,
                staff=staff,
                day=parse_day(request.data.get("date")),
                amount=Decimal(str(amount)),
                days=Decimal(str(request.data.get("days") or 1)),
                hours=Decimal(str(request.data["hours"])) if request.data.get("hours") else None,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "wage.entered", staff, {"amount": obj.amount, "date": obj.date})
        return Response(WageSerializer(obj).data, status=201)


class PayrollViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "payroll"

    @action(detail=False, methods=["get"])
    def report(self, request):
        return Response(payroll_report(request.restaurant, *period(request.query_params)))

    @action(detail=False, methods=["get"], url_path=r"person/(?P<staff_id>[0-9a-f-]{36})")
    def person(self, request, staff_id=None):
        """One person's account: pay earned, payments and advances."""
        staff = StaffProfile.objects.filter(restaurant=request.restaurant, pk=staff_id).first()
        if staff is None:
            return Response({"detail": "Staff not found"}, status=404)
        return Response({"name": staff.name, **staff_statement(staff, *period(request.query_params, days=90))})

    queryset = PayrollRun.objects.prefetch_related("slips__staff")
    serializer_class = PayrollSerializer
    # Runs are made by generate and changed by approve, update_slip and settle_slip.
    http_method_names = ["get", "post", "delete", "head", "options"]

    def create(self, request, *args, **kwargs):
        return Response({"detail": "Use generate to create a payroll"}, status=status.HTTP_405_METHOD_NOT_ALLOWED)

    def perform_destroy(self, instance):
        if instance.amount_paid > 0:
            raise serializers.ValidationError({"detail": "This payroll has payments, so it cannot be deleted"})
        with transaction.atomic():
            books.unpost("payrollrun", instance, self.request.user)
            instance.delete()

    @action(detail=False, methods=["post"])
    def generate(self, request):
        """
        Auto or manual payroll run.
        body: { period?: "YYYY-MM", mode?: "auto"|"manual", slips?: [...] }
        """
        mode = request.data.get("mode") or "auto"
        period = parse_period(request.data.get("period"))
        try:
            run = generate_monthly_payroll(
                restaurant=request.restaurant,
                period=period,
                mode=mode,
                slips=request.data.get("slips") or [],
                deduct_advances=bool(request.data.get("deduct_advances")),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "payroll.generated", run, {"mode": mode, "period": period})
        return Response(PayrollSerializer(run).data, status=201)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        run = self.get_object()
        if run.status != PayrollRun.Status.DRAFT:
            return Response({"detail": "This payroll is already approved"}, status=400)
        run.status = PayrollRun.Status.APPROVED
        run.approved_at = timezone.now()
        run.save(update_fields=["status", "approved_at", "updated_at"])
        books.post("payrollrun", run, request.user)
        log_action(request, "payroll.processed", run)
        return Response(PayrollSerializer(run).data)

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        """Mark every unpaid/partial slip as fully paid (legacy bulk settle)."""
        run = self.get_object()
        if run.status == PayrollRun.Status.DRAFT:
            return Response({"detail": "Approve payroll before paying"}, status=400)
        for slip in run.slips.exclude(payment_status="paid"):
            pending = slip.pending_amount
            if pending > 0:
                settle_payslip(
                    restaurant=request.restaurant,
                    slip=slip,
                    amount=pending,
                    method=request.data.get("method") or "Cash",
                    note=request.data.get("note") or "Full settlement",
                    user=request.user,
                )
        run.refresh_from_db()
        return Response(PayrollSerializer(run).data)

    @action(detail=True, methods=["post"])
    def settle_slip(self, request, pk=None):
        """Full or partial payment against one payslip."""
        run = self.get_object()
        slip = run.slips.filter(pk=request.data.get("slip_id")).first()
        if not slip:
            return Response({"detail": "Payslip not found"}, status=404)
        try:
            amount = Decimal(
                str(
                    request.data.get("amount")
                    if request.data.get("amount") is not None
                    else slip.pending_amount
                )
            )
            settle_payslip(
                restaurant=request.restaurant,
                slip=slip,
                amount=amount,
                method=request.data.get("method") or "Cash",
                note=request.data.get("note") or "",
                user=request.user,
                from_advance=bool(request.data.get("from_advance")),
                request_id=read_request_id(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        run.refresh_from_db()
        log_action(request, "payroll.slip_settled", run, {"slip_id": str(slip.id), "amount": str(amount)})
        return Response(PayrollSerializer(run).data)

    @action(detail=True, methods=["post"])
    def update_slip(self, request, pk=None):
        """Manually adjust a payslip inside a draft/approved run."""
        run = self.get_object()
        if run.status in (PayrollRun.Status.PAID, PayrollRun.Status.PARTIAL) and run.amount_paid > 0:
            return Response({"detail": "Cannot edit a payroll that already has payments"}, status=400)
        if run.status == PayrollRun.Status.PAID:
            return Response({"detail": "Cannot edit a paid payroll"}, status=400)
        slip_id = request.data.get("slip_id")
        slip = run.slips.filter(pk=slip_id).first()
        if not slip:
            return Response({"detail": "Payslip not found"}, status=404)

        gross = Decimal(str(request.data.get("gross", request.data.get("basic", slip.gross))))
        allowance = Decimal(str(request.data.get("allowance", slip.allowance)))
        overtime = Decimal(str(request.data.get("overtime", slip.overtime)))
        bonus = Decimal(str(request.data.get("bonus", slip.bonus)))
        advance = Decimal(str(request.data.get("advance", slip.advance)))
        deduction = Decimal(
            str(request.data.get("deduction", request.data.get("deductions", max(slip.deductions - slip.advance, 0))))
        )
        net = gross + allowance + overtime + bonus - deduction - advance
        owed = advances_owed(request.restaurant).get(slip.staff_id, Decimal("0"))
        with friendly_errors():
            # What this slip already holds back is free to be used again.
            check_slip(slip.staff, net, advance, owed + (slip.advance if slip.advance_tracked else 0))
        slip.gross = gross
        slip.allowance = allowance
        slip.overtime = overtime
        slip.bonus = bonus
        slip.advance = advance
        slip.deductions = deduction + advance
        slip.advance_tracked = True
        slip.net = net
        slip.source = "manual"
        slip.save()
        total = sum((s.net for s in run.slips.all()), Decimal("0"))
        run.total = total
        run.source = "manual"
        run.save(update_fields=["total", "source", "updated_at"])
        books.post("payrollrun", run, request.user)
        return Response(PayrollSerializer(run).data)
