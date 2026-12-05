from django.contrib import admin

from .models import AcademySignup


@admin.register(AcademySignup)
class AcademySignupAdmin(admin.ModelAdmin):
    """Read-only: rows change only through the forms and the import script."""

    list_display = ("id", "kind", "program", "session", "confirmed_at", "origin", "created_at")
    list_filter = ("kind", "program", "session", "origin", "is_test")
    search_fields = ("normalized_email",)
    ordering = ("-created_at",)
    exclude = ("confirmation_token_digest",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
