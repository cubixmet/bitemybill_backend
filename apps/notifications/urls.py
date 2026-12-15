from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.notifications.views import AlertChoiceView, DeviceView, NotificationViewSet, TestAlertView

router = DefaultRouter()
router.register("", NotificationViewSet, basename="notifications")
urlpatterns = [
    path("choices/", AlertChoiceView.as_view()),
    path("devices/", DeviceView.as_view()),
    path("test/", TestAlertView.as_view()),
    path("", include(router.urls)),
]
