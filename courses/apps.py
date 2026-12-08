from django.apps import AppConfig


class CoursesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "courses"

    def ready(self):
        from courses import (  # noqa: F401
            announcement_jobs,
            genmedia_approval,
            leaderboard,
            registration_digest_jobs,
            registration_jobs,
            scoring_jobs,
        )
        from allauth.account.signals import email_confirmed

        from courses.services.email_verification import on_account_email_confirmed

        email_confirmed.connect(
            on_account_email_confirmed, dispatch_uid="courses.email_verification.account_link"
        )
