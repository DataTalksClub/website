from django.apps import AppConfig


class CoursesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "courses"

    def ready(self):
        from allauth.account.signals import email_confirmed

        from courses import (  # noqa: F401
            announcement_jobs,
            certificate_jobs,
            coursework_opening_jobs,
            genmedia_approval,
            homework_statistics_jobs,
            invite_code_jobs,
            leaderboard,
            overdue_coursework_jobs,
            registration_digest_jobs,
            registration_jobs,
            repo_status_jobs,
            scoring_jobs,
        )
        from courses.views import homework_confirmation  # noqa: F401
        from courses.services.email_verification import on_account_email_confirmed
        from courses.services.learner_state import connect_learner_state_invalidation
        from courses.services.member_home_cache import connect_member_home_invalidation
        from courses.versioned_cache import connect_versioned_cache_invalidation

        email_confirmed.connect(
            on_account_email_confirmed, dispatch_uid="courses.email_verification.account_link"
        )
        connect_member_home_invalidation()
        connect_learner_state_invalidation()
        connect_versioned_cache_invalidation()
