from django.urls import path

from apps.billing.views import CouponRedeemView, WalletTopUpView, WalletVerifyView, WalletView

urlpatterns = [
    path("wallet/", WalletView.as_view()),
    path("wallet/top-up/", WalletTopUpView.as_view()),
    path("wallet/verify/", WalletVerifyView.as_view()),
    path("coupons/redeem/", CouponRedeemView.as_view()),
]
