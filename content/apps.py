from django.apps import AppConfig
from django.core.checks import Error, Warning, register
from django.core.exceptions import ImproperlyConfigured


def _s3_credentials_available() -> bool:
    """Whether the ambient boto3 chain can resolve AWS credentials.

    Offline and redacted: no network call, no secret material. A deployed
    ``s3`` workload with no resolvable credentials answers every recorded
    image with a fail-closed ``502`` and fails every content-sync media
    upload with ``store-unavailable``, so the deploy check names it loudly
    instead of leaving staging or production silently imageless.
    """

    try:
        import boto3  # type: ignore[import-untyped]
    except ImportError:
        return False
    try:
        return boto3.session.Session().get_credentials() is not None
    except Exception:
        return False


@register()
def public_media_store_check(app_configs, **kwargs):
    """Fail closed on a deployable media-store configuration that cannot serve.

    A *deployed* environment must read the published objects from the object store: the
    container image no longer carries them, so a deployed workload left on the filesystem
    backend would answer every recorded image with a fail-closed 502.  Both deployed
    environments are covered, not only production, because ``dev.datatalks.club`` runs the
    same image from the same build context.  A local checkout keeps the credential-free
    filesystem backend and is only *warned* when the root has not been hydrated, so a
    fresh clone is told which command to run instead of silently rendering broken images.
    """

    del app_configs, kwargs
    from .media_store import (
        DEPLOYED_ENVIRONMENTS,
        HYDRATE_COMMAND,
        SUPPORTED_BACKENDS,
        media_store_config,
    )

    try:
        config = media_store_config()
    except ImproperlyConfigured as exc:
        return [
            Error(
                str(exc),
                id="content.E003",
                hint="Set PUBLIC_MEDIA_STORE_BACKEND to one of: " + ", ".join(SUPPORTED_BACKENDS),
            )
        ]
    if config.environment in DEPLOYED_ENVIRONMENTS:
        if config.backend != "s3":
            return [
                Error(
                    "Public media must be served from the object store in a deployed environment.",
                    id="content.E004",
                    hint="Set PUBLIC_MEDIA_STORE_BACKEND=s3 for a deployed environment.",
                )
            ]
        if not config.s3_bucket:
            return [
                Error(
                    "The public media object store bucket is not configured.",
                    id="content.E005",
                    hint="Set PUBLIC_MEDIA_S3_BUCKET for the deployed environment.",
                )
            ]
        if not _s3_credentials_available():
            return [
                Error(
                    "The public media object store is configured but no AWS "
                    "credentials can be resolved in this environment.",
                    id="content.E006",
                    hint="Provide the media reader's AWS_ACCESS_KEY_ID and "
                    "AWS_SECRET_ACCESS_KEY (plus AWS_SESSION_TOKEN when the "
                    "role needs one) to the deployed workload; without them "
                    "every /images/ request and every content-sync media "
                    "upload fails with store-unavailable.",
                )
            ]
        return []
    if config.backend == "local" and not any(config.local_root.glob("*")):
        return [
            Warning(
                "The local public media root holds no projection objects.",
                id="content.W001",
                hint=f"Hydrate the checkout with: {HYDRATE_COMMAND}",
            )
        ]
    return []


class ContentConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "content"

    def ready(self) -> None:
        # Register the durable release invalidation intent handler.
        # Register the D2.2a site parsers (articles, people) with the
        # package content sync engine.
        from content import sync_parsers  # noqa: F401

        from . import jobs  # noqa: F401
