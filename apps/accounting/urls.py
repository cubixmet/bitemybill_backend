from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.accounting.views import (
    AccountViewSet,
    BalanceSheetView,
    BooksStatusView,
    CashbookView,
    CashEntryUndoView,
    DayClosingViewSet,
    GstReportView,
    JournalViewSet,
    MatchView,
    ProfitAndLossView,
    StartBooksView,
    SyncBooksView,
    TrialBalanceView,
)

router = DefaultRouter()
router.register("accounts", AccountViewSet, basename="acct-accounts")
router.register("journals", JournalViewSet, basename="acct-journals")
router.register("closings", DayClosingViewSet, basename="acct-closings")

urlpatterns = [
    path("trial-balance/", TrialBalanceView.as_view()),
    path("profit-and-loss/", ProfitAndLossView.as_view()),
    path("balance-sheet/", BalanceSheetView.as_view()),
    path("gst/", GstReportView.as_view()),
    path("sync/", SyncBooksView.as_view()),
    path("status/", BooksStatusView.as_view()),
    path("start/", StartBooksView.as_view()),
    path("cashbook/", CashbookView.as_view()),
    path("cashbook/match/", MatchView.as_view()),
    path("cashbook/<uuid:pk>/undo/", CashEntryUndoView.as_view()),
    path("", include(router.urls)),
]
