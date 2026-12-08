"""Staff setup for a cohort's milestone rewards (``courses.models.referral_rewards``).

One reward set per cohort with its rewards inline. A download reward's file
is uploaded through the inline's file field and stored in the database; the
admin shows only its name, size and checksum, never a link to the bytes.
"""

from django import forms
from django.contrib import admin
from unfold.admin import ModelAdmin, TabularInline  # type: ignore[import-untyped]

from courses.models.referral_rewards import ReferralReward, ReferralRewardSet


class ReferralRewardForm(forms.ModelForm):
    upload = forms.FileField(
        required=False,
        help_text="Download rewards only: the file learners get once unlocked and released.",
    )

    class Meta:
        model = ReferralReward
        fields = ("threshold", "position", "kind", "title", "description", "event", "released")

    def clean(self):
        cleaned = super().clean() or {}
        upload = cleaned.get("upload")
        if upload is not None:
            # The model's ValidationError is the form's: it lands on the inline row.
            self.instance.kind = cleaned.get("kind") or self.instance.kind
            self.instance.set_file(
                name=upload.name, content_type=upload.content_type, data=upload.read()
            )
        return cleaned


class ReferralRewardInline(TabularInline):
    model = ReferralReward
    form = ReferralRewardForm
    extra = 0
    raw_id_fields = ("event",)
    readonly_fields = ("file_name", "file_size", "file_sha256", "file_uploaded_at")
    fields = (
        "threshold",
        "position",
        "kind",
        "title",
        "description",
        "event",
        "released",
        "upload",
        "file_name",
        "file_size",
        "file_sha256",
        "file_uploaded_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).defer("file_bytes")


@admin.register(ReferralRewardSet)
class ReferralRewardSetAdmin(ModelAdmin):
    list_display = ("cohort", "campaign", "published", "updated_at")
    list_filter = ("published",)
    raw_id_fields = ("cohort", "campaign")
    inlines = (ReferralRewardInline,)
