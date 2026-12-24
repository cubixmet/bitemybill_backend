from django.urls import path

from apps.orders.storefront import (
    StorefrontAlertChoiceView,
    StorefrontAlertsView,
    StorefrontBillView,
    StorefrontCheckoutView,
    StorefrontContactView,
    StorefrontDeviceView,
    StorefrontHomeView,
    StorefrontLoyaltyMeView,
    StorefrontLoyaltyRedeemView,
    StorefrontLoyaltyView,
    StorefrontMenuView,
    StorefrontOrderCancelView,
    StorefrontOrdersView,
    StorefrontRegisterView,
    StorefrontTablesView,
)
from apps.restaurants.wifi import GuestContactView, GuestCoverView, GuestNoticeView, GuestVisitView, GuestWifiView

urlpatterns = [
    path("<slug:slug>/", StorefrontHomeView.as_view()),
    path("<slug:slug>/alerts/", StorefrontAlertsView.as_view()),
    path("<slug:slug>/alerts/choices/", StorefrontAlertChoiceView.as_view()),
    path("<slug:slug>/alerts/devices/", StorefrontDeviceView.as_view()),
    path("<slug:slug>/contact/", StorefrontContactView.as_view()),
    path("<slug:slug>/register/", StorefrontRegisterView.as_view()),
    path("<slug:slug>/menu/", StorefrontMenuView.as_view()),
    path("<slug:slug>/tables/", StorefrontTablesView.as_view()),
    path("<slug:slug>/tables/<uuid:pk>/bill/", StorefrontBillView.as_view()),
    path("<slug:slug>/checkout/", StorefrontCheckoutView.as_view()),
    path("<slug:slug>/orders/", StorefrontOrdersView.as_view()),
    path("<slug:slug>/orders/<uuid:pk>/", StorefrontOrdersView.as_view()),
    path("<slug:slug>/orders/<uuid:pk>/cancel/", StorefrontOrderCancelView.as_view()),
    path("<slug:slug>/loyalty/", StorefrontLoyaltyView.as_view()),
    path("<slug:slug>/loyalty/me/", StorefrontLoyaltyMeView.as_view()),
    path("<slug:slug>/loyalty/redeem/", StorefrontLoyaltyRedeemView.as_view()),
    path("<slug:slug>/wifi/", GuestWifiView.as_view()),
    path("<slug:slug>/wifi/cover/", GuestCoverView.as_view()),
    path("<slug:slug>/wifi/notice/", GuestNoticeView.as_view()),
    path("<slug:slug>/wifi/visits/", GuestVisitView.as_view()),
    path("<slug:slug>/wifi/contact/", GuestContactView.as_view()),
]
