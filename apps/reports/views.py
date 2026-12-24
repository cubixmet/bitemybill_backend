from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, F, Q, Sum
from django.db.models.functions import ExtractHour
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounting.forms import period
from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.delivery.models import DeliveryJob
from apps.expenses.models import Expense
from apps.inventory.models import InventoryItem
from apps.menu.models import MenuCategory, MenuItem
from apps.orders.models import DiningTable, KitchenTicket, Order, OrderItem
from apps.production.models import ProductionBatch
from apps.reports import operations
from apps.reports.combos import combo_report
from apps.reports.dish_profit import dish_profit
from apps.reports.food_cost import cost_history, food_cost_report, limits
from apps.reports.profit import profit_report
from apps.reports.sales import sales_report
from apps.staff.models import Attendance, PayrollRun


class _Percent(serializers.DecimalField):
    def __init__(self, **kwargs):
        super().__init__(max_digits=5, decimal_places=2, min_value=Decimal("0"), max_value=Decimal("100"), **kwargs)


# Sales less what was given back.
NET_SALES = Sum(F("total") - F("returned_amount"))


class OverviewReport(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "reports"

    def get(self, request):
        r = request.restaurant
        today = timezone.localdate()
        start_week = today - timedelta(days=6)
        orders = Order.objects.filter(restaurant=r, placed_at__date=today).exclude(status="cancelled")
        week = Order.objects.filter(restaurant=r, placed_at__date__gte=start_week).exclude(status="cancelled")
        sales = orders.aggregate(s=NET_SALES, n=Count("id"))
        by_type = list(orders.values("order_type").annotate(count=Count("id"), amount=NET_SALES))
        expenses = Expense.objects.filter(restaurant=r, date=today).aggregate(s=Sum("amount"))
        kitchen_open = KitchenTicket.objects.filter(restaurant=r).exclude(stage="completed").exclude(order__status="cancelled").count()
        table_stats = DiningTable.objects.filter(restaurant=r).aggregate(
            total=Count("id"),
            occupied=Count("id", filter=Q(status="occupied")),
        )
        low_stock = [
            {"id": str(i.id), "name": i.name, "quantity": i.quantity, "minimum": i.minimum, "unit": i.unit.code}
            for i in InventoryItem.objects.filter(
                restaurant=r, deleted_at__isnull=True, quantity__lte=F("minimum")
            ).select_related("unit")
        ]
        by_day = {
            row["placed_at__date"]: row
            for row in week.values("placed_at__date").annotate(s=NET_SALES, n=Count("id"))
        }
        daily_sales = []
        for offset in range(6, -1, -1):
            day = today - timedelta(days=offset)
            agg = by_day.get(day) or {}
            daily_sales.append({"date": str(day), "sales": agg.get("s") or 0, "orders": agg.get("n") or 0})
        item_sales = list(
            OrderItem.objects.filter(order__restaurant=r, order__placed_at__date=today)
            .exclude(order__status="cancelled")
            .values("name")
            .annotate(qty=Sum("quantity"), amount=Sum(F("unit_price") * F("quantity")))
            .order_by("-qty")[:8]
        )
        production = list(
            ProductionBatch.objects.filter(restaurant=r, created_at__date=today).values(
                "product_name", "planned_qty", "actual_qty", "wastage_qty", "status"
            )
        )
        payroll = PayrollRun.objects.filter(restaurant=r).order_by("-created_at").first()
        present = Attendance.objects.filter(restaurant=r, date=today, mark__in=["present", "late", "half_day"]).count()
        hours = {
            row["hour"]: row["sales"]
            for row in orders.order_by().values(hour=ExtractHour("placed_at")).annotate(sales=NET_SALES)
        }
        deliveries = list(
            DeliveryJob.objects.filter(restaurant=r)
            .exclude(status__in=[DeliveryJob.Status.DELIVERED, DeliveryJob.Status.CANCELLED])
            .select_related("order", "agent")
            .order_by("created_at")
        )
        recent = Order.objects.filter(restaurant=r).order_by("-placed_at")[:8]
        return Response(
            {
                "date": str(today),
                "sales": sales["s"] or 0,
                "orders": sales["n"] or 0,
                "expenses": expenses["s"] or 0,
                "by_type": by_type,
                "kitchen_open": kitchen_open,
                "tables_total": table_stats["total"] or 0,
                "tables_occupied": table_stats["occupied"] or 0,
                "low_stock": low_stock,
                "hourly_sales": [{"hour": hour, "sales": hours[hour]} for hour in sorted(hours)],
                "deliveries": [
                    {
                        "id": str(job.pk),
                        "number": job.order.number,
                        "address": job.address,
                        "agent": job.agent.name if job.agent else "",
                        "status": job.get_status_display(),
                    }
                    for job in deliveries[:6]
                ],
                "deliveries_open": len(deliveries),
                "daily_sales": daily_sales,
                "item_sales": item_sales,
                "production": production,
                "payroll_total": payroll.total if payroll else 0,
                "attendance_present": present,
                "recent_orders": [
                    {
                        "id": str(o.id),
                        "number": o.number,
                        "customer_name": o.customer_name,
                        "order_type": o.order_type,
                        "status": o.status,
                        "payment_status": o.payment_status,
                        "total": o.total,
                        "placed_at": o.placed_at,
                    }
                    for o in recent
                ],
                "profit": (sales["s"] or Decimal("0")) - (expenses["s"] or Decimal("0")),
            }
        )


class _PeriodReport(APIView):
    """?from&to, the last 30 days if left out. `by` is day, month or year where there is a trend."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "reports"

    def get(self, request):
        start, end = period(request.query_params)
        return Response(self.report(request, start, end, request.query_params.get("by") or ""))


class DishProfitReport(_PeriodReport):
    def report(self, request, start, end, by):
        combos = request.query_params.get("combos") == "1"
        rows = dish_profit(request.restaurant, date_from=start, date_to=end, combos_only=combos)
        return {"from": start, "to": end, "rows": rows}


class ComboReport(_PeriodReport):
    def report(self, request, start, end, by):
        return combo_report(request.restaurant, start=start, end=end, by=by)


class SalesReport(_PeriodReport):
    def report(self, request, start, end, by):
        return sales_report(request.restaurant, start=start, end=end, by=by)


class StockReport(_PeriodReport):
    def report(self, request, start, end, by):
        return operations.stock_report(request.restaurant, start=start, end=end)


class ProductionReport(_PeriodReport):
    def report(self, request, start, end, by):
        return operations.production_report(request.restaurant, start=start, end=end)


class StaffReport(_PeriodReport):
    permission_scope = "staff"

    def report(self, request, start, end, by):
        membership = getattr(request, "membership", None)
        with_pay = membership is None or membership.has_permission("payroll", "View")
        return operations.staff_report(request.restaurant, start=start, end=end, with_pay=with_pay)


class ExpenseReport(_PeriodReport):
    permission_scope = "expenses"

    def report(self, request, start, end, by):
        return operations.expense_report(request.restaurant, start=start, end=end, by=by)


class ProfitReport(_PeriodReport):
    permission_scope = "accounting"

    def report(self, request, start, end, by):
        return profit_report(request.restaurant, start=start, end=end, by=by)


class FoodCostReport(_PeriodReport):
    permission_scope = "recipe_costs"

    def report(self, request, start, end, by):
        return food_cost_report(request.restaurant, start=start, end=end, by=by)


class LimitsForm(serializers.Serializer):
    """Limits for the shop, and targets for one dish or category. Empty returns to the wider target."""

    target_food_cost_pct = _Percent(required=False)
    min_margin_pct = _Percent(required=False)
    cost_rise_alert_pct = _Percent(required=False)
    waste_alert_pct = _Percent(required=False)


class FoodCostLimits(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "recipe_costs"

    def patch(self, request):
        form = LimitsForm(data=request.data)
        form.is_valid(raise_exception=True)
        settings = request.restaurant.settings
        for name, value in form.validated_data.items():
            setattr(settings, name, value)
        settings.save()
        log_action(request, "food_cost.limits", settings, {k: str(v) for k, v in form.validated_data.items()})
        return Response(limits(request.restaurant))


class DishTarget(APIView):
    """GET the cost history of a dish. PATCH {"target_food_cost_pct": 30 or null}."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "recipe_costs"
    model = MenuItem

    def _find(self, request, pk):
        return get_object_or_404(self.model, pk=pk, restaurant=request.restaurant, deleted_at__isnull=True)

    def get(self, request, pk):
        return Response({"history": cost_history(self._find(request, pk))})

    def patch(self, request, pk):
        found = self._find(request, pk)
        found.target_food_cost_pct = _Percent(allow_null=True).run_validation(request.data.get("target_food_cost_pct"))
        found.save(update_fields=["target_food_cost_pct", "updated_at"])
        log_action(request, "food_cost.target", found, {"target": str(found.target_food_cost_pct)})
        return Response({"target_food_cost_pct": found.target_food_cost_pct})


class CategoryTarget(DishTarget):
    model = MenuCategory
    http_method_names = ["patch", "options"]
