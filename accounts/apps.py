from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self):
        from django.db.backends.signals import connection_created

        import accounts.checks  # noqa: F401  (registers the sign-in provider check)
        import accounts.erasure_jobs  # noqa: F401
        import accounts.identity_monitoring  # noqa: F401  (identity audit monitor)
        import accounts.newsletter_jobs  # noqa: F401  (Relay newsletter push handlers)
        import accounts.signals  # noqa: F401

        connection_created.connect(
            _register_login_normalizer, dispatch_uid="accounts.login_normalize"
        )
        _install_signin_shortcuts()


def _install_signin_shortcuts() -> None:
    """Sign-in callback statement savings (intake f4482c77); see ``accounts.auth``."""

    from allauth.socialaccount.models import SocialApp
    from django.conf import settings
    from django.contrib.auth.signals import user_logged_in
    from django.db.models.signals import m2m_changed

    from accounts.auth import (
        install_social_login_lookup,
        invalidate_social_app_cache,
        update_last_login,
        warm_signin_runtime,
    )
    from accounts.views.account_toggles import STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES

    configured_routes = frozenset(getattr(settings, "DB_REPLICA_UNTIL_WRITE_URL_NAMES", ()))
    if not STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES <= configured_routes:
        settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES = (
            configured_routes | STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES
        )

    install_social_login_lookup()
    # Same dispatch_uid as django.contrib.auth's receiver: whichever app is
    # ready first, only the hourly-for-social version stays connected.
    user_logged_in.disconnect(dispatch_uid="update_last_login")
    user_logged_in.connect(update_last_login, dispatch_uid="update_last_login", weak=False)
    # django-loginas suppresses the receiver around an impersonation and then
    # reconnects the function it imported, Django's stock one, under the same
    # dispatch_uid: after the first "log in as" every sign-in in that process
    # wrote last_login again.  Point it at ours so it restores what it removed.
    import loginas.utils

    loginas.utils.update_last_login = update_last_login
    m2m_changed.connect(
        invalidate_social_app_cache,
        sender=SocialApp.sites.through,
        dispatch_uid="accounts.auth.invalidate_social_app_cache",
        weak=False,
    )
    warm_signin_runtime()


def _register_login_normalizer(sender, connection, **kwargs):
    if connection.vendor == "sqlite":
        from accounts.identity_values import normalize_account_email

        connection.connection.create_function(
            "login_normalize", 1, normalize_account_email, deterministic=True
        )
