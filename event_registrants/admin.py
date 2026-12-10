"""Django admin registrations for community_base EventSeries."""

from __future__ import annotations

from community_base.events.models import Event, EventSeries
from django.contrib import admin


class EventSeriesEventInline(admin.TabularInline):
    model = Event
    fields = ("public_id", "title", "status", "start_datetime", "series_position")
    readonly_fields = ("public_id", "title", "status", "start_datetime")
    extra = 0
    show_change_link = False
    can_delete = False
    ordering = ("start_datetime", "pk")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(EventSeries)
class EventSeriesAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "visibility",
        "is_active",
        "cadence",
        "event_count",
        "updated_at",
    )
    list_filter = ("visibility", "is_active", "cadence")
    search_fields = ("name", "slug", "description")
    prepopulated_fields = {"slug": ("name",)}
    inlines = (EventSeriesEventInline,)
