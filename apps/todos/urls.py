from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.todos.views import RoutineViewSet, TodoViewSet

router = DefaultRouter()
router.register("routines", RoutineViewSet, basename="routines")
router.register("", TodoViewSet, basename="todos")
urlpatterns = [path("", include(router.urls))]
