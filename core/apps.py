from django.apps import AppConfig
from django.core.signals import setting_changed
from django.dispatch import receiver


@receiver(setting_changed)
def _drop_runtime_settings_cache(sender: object, **kwargs: object) -> None:
    """Forget resolved values whenever ``django.conf.settings`` is rewritten.

    ``django.conf.settings`` is the third resolution layer, so a value cached
    from it would survive an ``override_settings`` block and answer with the
    setting the test just replaced.  The signal fires only when a setting is
    overridden or restored, which in practice means tests.
    """

    del sender, kwargs
    from core.runtime_config import reset_runtime_settings_cache

    reset_runtime_settings_cache()


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self) -> None:
        """Register the code-owned settings before anything can resolve one.

        Both registries are import side effects, and a setting that is not
        registered cannot be read, written through the admin API, or listed --
        ``core.runtime_config`` raises instead of guessing.  Importing them here
        is what makes the registration unconditional rather than a consequence
        of whichever adapter happened to be imported first.
        """

        from django.db.models.signals import post_delete, post_save

        # mail_template_jobs registers the worker's mail version refresh.
        # mail_canary registers the hourly large-payload mail canary.
        from core import (  # noqa: F401
            mail_canary,
            mail_template_jobs,
            newsletter,
            operational_settings,
            site_settings,
        )
        from core.home_auth_cache import connect_home_auth_invalidation
        from core.page_cache import _handle_model_write
        from core.relay_diagnostics import install_relay_diagnostics
        from core.ttl_cache import invalidate_ttl_caches_for_model

        install_relay_diagnostics()
        connect_home_auth_invalidation()

        def _handle_ttl_cache_write(sender: type, **kwargs: object) -> None:
            del kwargs
            invalidate_ttl_caches_for_model(sender)

        post_save.connect(
            _handle_ttl_cache_write,
            dispatch_uid="core.ttl_cache.invalidate_on_write",
            weak=False,
        )
        post_delete.connect(
            _handle_ttl_cache_write,
            dispatch_uid="core.ttl_cache.invalidate_on_delete",
            weak=False,
        )

        # The anonymous page cache keys carry no content stamp (a hit costs
        # only its two cache-table reads), so any database write must orphan
        # the stored pages instead: the receiver is global on purpose, so a
        # future content-owned model cannot silently fall outside a curated
        # list. The handler early-returns wherever the cache flag is off
        # (tests, local development), and serving a public page performs no
        # writes, so ordinary anonymous traffic never churns the cache.
        post_save.connect(
            _handle_model_write,
            dispatch_uid="core.page_cache.invalidate_on_write",
            weak=False,
        )
        post_delete.connect(
            _handle_model_write,
            dispatch_uid="core.page_cache.invalidate_on_delete",
            weak=False,
        )
