from django.apps import AppConfig


class EventLivestreamConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "event_livestream"
    verbose_name = "Event livestream automation"

    def ready(self) -> None:
        # Register the per-minute reconcile schedule and its job handler.
        from . import jobs  # noqa: F401
