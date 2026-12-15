from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.meal_plans.views import MealPlanViewSet, SubscriptionViewSet

router = DefaultRouter()
router.register("plans", MealPlanViewSet, basename="meal-plans")
router.register("subscriptions", SubscriptionViewSet, basename="meal-subscriptions")
urlpatterns = [path("", include(router.urls))]
