from django.contrib import admin

from courses.models import CourseOperatorScope


@admin.register(CourseOperatorScope)
class CourseOperatorScopeAdmin(admin.ModelAdmin):
    list_display = ("user", "course", "granted_by", "created_at")
    list_filter = ("course",)
    search_fields = ("user__username", "user__email", "course__slug", "course__title")
    raw_id_fields = ("user", "course", "granted_by")
    readonly_fields = ("created_at",)
