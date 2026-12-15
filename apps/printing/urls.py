from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.printing import views

router = DefaultRouter()
router.register("printers", views.PrinterViewSet, basename="printers")
router.register("helpers", views.HelperViewSet, basename="print-helpers")
urlpatterns = [
    path("jobs/", views.JobView.as_view()),
    path("jobs/<uuid:pk>/retry/", views.JobRetryView.as_view()),
    path("helper/file/", views.HelperFileView.as_view()),
    path("helper/hello/", views.HelperHelloView.as_view()),
    path("helper/next/", views.HelperNextView.as_view()),
    path("helper/jobs/<uuid:pk>/done/", views.HelperDoneView.as_view()),
    path("", include(router.urls)),
]
