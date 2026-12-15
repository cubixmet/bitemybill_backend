from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.expenses.views import BillViewSet, CategoryViewSet, ExpenseViewSet, RecurringBillViewSet

router = DefaultRouter()
router.register("categories", CategoryViewSet, basename="exp-cats")
router.register("bills", BillViewSet, basename="bills")
router.register("recurring", RecurringBillViewSet, basename="recurring-bills")
router.register("", ExpenseViewSet, basename="expenses")
urlpatterns = [path("", include(router.urls))]
