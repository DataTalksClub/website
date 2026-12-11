"""Copy the removed entrance answers' bio into an empty profile bio.

The old questionnaire (who/what/work) is deleted in 0003; where the account's
profile has no bio, the submitted ``what`` becomes it. Rows whose profile
already has a bio, and empty answers, are left alone.
"""

from django.db import migrations


def copy_entrance_bios(apps, schema_editor):
    EntranceAnswers = apps.get_model("onboarding", "EntranceAnswers")
    LearnerProfile = apps.get_model("courses", "LearnerProfile")
    for answers in EntranceAnswers.objects.order_by("pk").iterator():
        bio = (answers.what or "").strip()
        if not bio:
            continue
        profile = LearnerProfile.objects.filter(user_id=answers.user_id).first()
        if profile is None:
            LearnerProfile.objects.create(user_id=answers.user_id, about_me=bio[:2000])
        elif not (profile.about_me or "").strip():
            profile.about_me = bio[:2000]
            profile.save(update_fields=["about_me"])


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0082_registration_digest_intent_ids"),
        ("onboarding", "0001_initial"),
    ]

    operations = [migrations.RunPython(copy_entrance_bios, migrations.RunPython.noop)]
