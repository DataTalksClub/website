from django.apps import AppConfig


class EventRegistrantsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "event_registrants"
    verbose_name = "Event registrants"

    def ready(self) -> None:
        import event_registrants.checks  # noqa: F401
        import event_registrants.newsletter_contacts  # noqa: F401
        import event_registrants.signals  # noqa: F401
        from event_registrants import host_reminders, signup_events
        from event_registrants.registrant_mail import register_jobs

        register_jobs()
        host_reminders.register_jobs()
        signup_events.register_jobs()
