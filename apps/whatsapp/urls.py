from django.urls import path

from apps.whatsapp.views import CheckView, ConnectionView, ConnectView, StartView

urlpatterns = [
    path("", ConnectionView.as_view()),
    path("start/", StartView.as_view()),
    path("connect/", ConnectView.as_view()),
    path("check/", CheckView.as_view()),
]
