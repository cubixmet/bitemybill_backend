from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.loyalty.views import (
    LedgerViewSet,
    OptionsView,
    ProgramViewSet,
    RedeemView,
    RewardViewSet,
    RuleViewSet,
    SummaryView,
)

router = DefaultRouter()
router.register("programs", ProgramViewSet, basename="loyalty-programs")
router.register("rules", RuleViewSet, basename="loyalty-rules")
router.register("rewards", RewardViewSet, basename="loyalty-rewards")
router.register("ledger", LedgerViewSet, basename="loyalty-ledger")

urlpatterns = [
    path("redeem/", RedeemView.as_view()),
    path("options/", OptionsView.as_view()),
    path("summary/", SummaryView.as_view()),
    path("", include(router.urls)),
]
