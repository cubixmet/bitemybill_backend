from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.restaurants.bill_banner import BillBannerView
from apps.restaurants.roles import RoleViewSet
from apps.restaurants.storefront_admin_views import (
    StorefrontAPITokenListCreateView,
    StorefrontAPITokenRevokeView,
    StorefrontConfigView,
)
from apps.restaurants.tax_slabs import TaxSlabViewSet
from apps.restaurants.views import (
    MembershipViewSet,
    ModuleToggleView,
    MyRestaurantsView,
    RestaurantDetailView,
    RestaurantSettingsView,
)
from apps.restaurants.wifi import WifiCoverView, WifiGuestsView, WifiPortalView

router = DefaultRouter()
router.register("current/gst-slabs", TaxSlabViewSet, basename="gst-slabs")
router.register("roles", RoleViewSet, basename="roles")
router.register("memberships", MembershipViewSet, basename="memberships")

urlpatterns = [
    path("", MyRestaurantsView.as_view()),
    path("<uuid:pk>/", RestaurantDetailView.as_view()),
    path("current/settings/", RestaurantSettingsView.as_view()),
    path("current/bill-banner/", BillBannerView.as_view()),
    path("current/wifi/", WifiPortalView.as_view()),
    path("current/wifi/cover/", WifiCoverView.as_view()),
    path("current/wifi/guests/", WifiGuestsView.as_view()),
    path("current/wifi/guests/<uuid:pk>/", WifiGuestsView.as_view()),
    path("current/modules/", ModuleToggleView.as_view()),
    path("current/storefront/", StorefrontConfigView.as_view()),
    path("current/storefront/tokens/", StorefrontAPITokenListCreateView.as_view()),
    path("current/storefront/tokens/<uuid:pk>/revoke/", StorefrontAPITokenRevokeView.as_view()),
    path("", include(router.urls)),
]
