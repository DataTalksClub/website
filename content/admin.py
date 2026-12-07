"""Admin for the generated social cards (``content.social_images``).

The rows are a cache of rendered pictures; the actions redraw them.  A page
names its card by a digest of the card's content, so a content change needs no
action -- these are for a drawing change that did not bump
``TEMPLATE_VERSION``, or to check a render.
"""

from django.contrib import admin, messages
from django.utils.html import format_html
from unfold.admin import ModelAdmin  # type: ignore[import-untyped]

from content.models import SocialImage
from content.social_images.store import regenerate
from content.social_images.subjects import image_path


@admin.action(description="Regenerate the selected social images")
def regenerate_selected(modeladmin, request, queryset):
    subjects = sorted(set(queryset.values_list("subject_kind", "subject_key")))
    redrawn = sum(1 for kind, key in subjects if regenerate(kind, key) is not None)
    modeladmin.message_user(
        request, f"Regenerated {redrawn} of {len(subjects)} social images.", messages.SUCCESS
    )


@admin.action(description="Regenerate ALL social images (each redraws on its next request)")
def regenerate_every(modeladmin, request, queryset):
    """Drop every stored picture; each card is redrawn lazily when next fetched.

    Rendering all of them here (~1,500 subjects) would outlast a web request;
    ``manage.py regenerate_social_images --all`` draws them eagerly.
    """

    del queryset
    removed, _ = SocialImage.objects.all().delete()
    modeladmin.message_user(
        request,
        f"Cleared {removed} stored social images; each redraws on its next request.",
        messages.SUCCESS,
    )


@admin.register(SocialImage)
class SocialImageAdmin(ModelAdmin):
    list_display = (
        "subject_kind",
        "subject_key",
        "digest",
        "template_version",
        "render_ms",
        "created_at",
        "preview",
    )
    list_filter = ("subject_kind", "template_version")
    search_fields = ("subject_key", "digest")
    readonly_fields = (
        "digest",
        "subject_kind",
        "subject_key",
        "template_version",
        "width",
        "height",
        "render_ms",
        "created_at",
        "preview",
    )
    exclude = ("image",)
    actions = [regenerate_selected, regenerate_every]

    @admin.display(description="Picture")
    def preview(self, obj):
        return format_html(
            '<a href="{0}" target="_blank" rel="noopener">open</a>',
            image_path(obj.subject_kind, obj.subject_key, obj.digest),
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
