from django.urls import path

from apps.reports import views

urlpatterns = [
    path("overview/", views.OverviewReport.as_view()),
    path("dish-profit/", views.DishProfitReport.as_view()),
    path("combos/", views.ComboReport.as_view()),
    path("sales/", views.SalesReport.as_view()),
    path("stock/", views.StockReport.as_view()),
    path("production/", views.ProductionReport.as_view()),
    path("staff/", views.StaffReport.as_view()),
    path("expenses/", views.ExpenseReport.as_view()),
    path("profit/", views.ProfitReport.as_view()),
    path("food-cost/", views.FoodCostReport.as_view()),
    path("food-cost/limits/", views.FoodCostLimits.as_view()),
    path("food-cost/dishes/<uuid:pk>/", views.DishTarget.as_view()),
    path("food-cost/categories/<uuid:pk>/", views.CategoryTarget.as_view()),
]
