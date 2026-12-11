"""Copy the removed request questionnaire's bio into an empty profile bio.

The old who/work/what columns are dropped in 0011; where the applicant's
profile has no bio, the request's ``what`` becomes it. Rows whose profile
already has a bio, and empty requests, are left alone.
"""

from django.db import migrations


def copy_application_bios(apps, schema_editor):
    Application = apps.get_model("slack_access", "Application")
    LearnerProfile = apps.get_model("courses", "LearnerProfile")
    for application in Application.objects.order_by("pk").iterator():
        bio = (application.what or "").strip()
        if not bio:
            continue
        profile = LearnerProfile.objects.filter(user_id=application.user_id).first()
        if profile is None:
            LearnerProfile.objects.create(user_id=application.user_id, about_me=bio[:2000])
        elif not (profile.about_me or "").strip():
            profile.about_me = bio[:2000]
            profile.save(update_fields=["about_me"])


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0082_registration_digest_intent_ids"),
        ("slack_access", "0009_linkedin_identity_verification_issue"),
    ]

    operations = [migrations.RunPython(copy_application_bios, migrations.RunPython.noop)]
