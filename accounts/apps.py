from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self):
        import accounts.checks  # noqa: F401  (registers the sign-in provider check)
        import accounts.newsletter_jobs  # noqa: F401  (Relay newsletter push handlers)
        import accounts.signals  # noqa: F401
