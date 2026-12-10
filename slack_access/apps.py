from django.apps import AppConfig


class SlackAccessConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "slack_access"

    def ready(self):
        from . import (
            enforcement,  # noqa: F401  (registers the join-flow jobs and sync schedule)
            join_settings,  # noqa: F401  (registers slack_join_enforcement)
            rate_limits,  # noqa: F401  (registers the purge schedule)
        )
