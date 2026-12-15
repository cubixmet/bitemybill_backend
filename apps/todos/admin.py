from django.contrib import admin

from apps.todos.models import Todo


@admin.register(Todo)
class TodoAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "status",
        "priority",
        "assigned_to",
        "due_at",
        "remind_at",
        "alarm_enabled",
        "restaurant",
    )
    list_filter = ("status", "priority", "alarm_enabled")
    search_fields = ("title", "notes")
    raw_id_fields = ("assigned_to", "created_by", "restaurant")
