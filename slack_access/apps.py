from django.apps import AppConfig


class SlackAccessConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "slack_access"

    def ready(self):
        from . import (
            enforcement,  # noqa: F401  (registers the join-flow jobs and sync schedule)
            join_code_pending,  # noqa: F401  (registers the code-first join receivers)
            rate_limits,  # noqa: F401  (registers the purge schedule)
        )
