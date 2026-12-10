from django.apps import AppConfig


class OnboardingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "onboarding"

    def ready(self) -> None:
        from .handlers import register_builtin_handlers

        register_builtin_handlers()

        from . import jobs  # noqa: F401  (registers the purge schedule)
        from .partner_codes import redeem_for_intent
        from .partners import register_partner_hook

        register_partner_hook(redeem_for_intent)
