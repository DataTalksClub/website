from django.apps import AppConfig


class EventRegistrantsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "event_registrants"
    verbose_name = "Event registrants"

    def ready(self) -> None:
        from community_base.events.signals import series_occurrence_reconciled, series_registered

        import event_registrants.checks  # noqa: F401
        import event_registrants.newsletter_contacts  # noqa: F401
        import event_registrants.signals  # noqa: F401
        from event_registrants import host_reminders, signup_events, verification_expiry
        from event_registrants.registrant_mail import register_jobs
        from events import launch_mail, series_mail  # noqa: F401
        from events.series_mail import SERIES_CONFIRMED_HANDLER, series_confirmation_job

        series_registered.connect(
            series_mail.send_series_registration, dispatch_uid="dtc.send_series_registration"
        )
        series_occurrence_reconciled.connect(
            series_mail.queue_series_occurrence_mail,
            dispatch_uid="dtc.queue_series_occurrence_mail",
        )

        register_jobs()
        host_reminders.register_jobs()
        signup_events.register_jobs()
        verification_expiry.register_jobs()
        from community_base.jobs.registry import register_handler

        register_handler(SERIES_CONFIRMED_HANDLER)(series_confirmation_job)
