import contextlib
from pathlib import Path

from dotenv import load_dotenv

# `.env` is a local-development convenience only. Deployed settings never load it.
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from .base import *  # noqa: E402,F403

DEBUG = True
# The workstation follows the CMP's usable local account flow through the
# bounded development-owner form.  This override is local-only; test,
# development, and production settings keep their explicit environment
# boundaries from ``website.settings.base``.
DEVELOPMENT_OWNER_LOGIN_ENABLED = True
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", LOCAL_DEVELOPMENT_SECRET_KEY)  # noqa: F405
ALLOWED_HOSTS = env_list(  # noqa: F405
    "DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1],testserver,dev.datatalks.club"
)
CSRF_TRUSTED_ORIGINS = env_list(  # noqa: F405
    "DJANGO_CSRF_TRUSTED_ORIGINS", "http://localhost:8000,https://dev.datatalks.club"
)
# SQLite cannot create parent directories. These settings also boot inside a bare
# container (the scheduled image smoke test) where the gitignored `.tmp/` does not
# exist, so the default database path below would fail with "unable to open
# database file"; /app/.tmp is mounted writable in the container smoke test, while
# /app itself is root-owned, so PUBLIC_MEDIA_LOCAL_ROOT creation suppresses
# PermissionError inside the container.
(BASE_DIR / ".tmp").mkdir(parents=True, exist_ok=True)
with contextlib.suppress(PermissionError):
    PUBLIC_MEDIA_LOCAL_ROOT.mkdir(parents=True, exist_ok=True)  # noqa: F405
DATABASES = {
    "default": sqlite_database_from_environment(  # noqa: F405
        environment=RuntimeEnvironment.LOCAL,  # noqa: F405
        default_path=BASE_DIR / ".tmp" / "local.sqlite3",  # noqa: F405
    )
}
NOINDEX = True
# Unlike `website.settings.development`, the workstation runs no Relay ingress to
# receive durable-job callbacks, so the `relay` backend from `website.settings.base`
# would only ever fail to submit. Match `local_review`/`test` and run jobs inline.
# MAIL_BACKEND has the identical problem one level down: with jobs now running
# inline, a real `cb_mail.deliver` job (e.g. an enrollment confirmation) tries a
# real relay delivery with no `RELAY_BASE_URL` configured and fails outright,
# instead of the harmless queued-but-never-submitted state the old JOBS_BACKEND
# left it in. `memory` matches `website.settings.test`.
# A workstation never talks to the real Relay, whatever the shell exports: the
# newsletter and registration contact pushes fail closed (logged, by id) instead
# of writing real subscriptions. The opt-in outbox below is the only Relay here.
COMMUNITY_BASE = {
    **COMMUNITY_BASE,  # noqa: F405
    "JOBS_BACKEND": "sync",
    "MAIL_BACKEND": "memory",
    "RELAY_BASE_URL": "",
    "RELAY_API_KEY": "",
}
RELAY_NEWSLETTER_API_KEY = ""
# Opt-in local email testing against a Relay-compatible outbox
# (https://github.com/DataTalksClub/outbox): DTC_LOCAL_OUTBOX_URL switches
# mail to the real `relay` backend pointed at it, so every message renders and
# shows up in the outbox's browser inbox. Jobs stay inline. The key and the
# callback secret are fixed local placeholders (never real Relay values); the
# outbox accepts any key and signs its delivery callbacks with
# LOCAL_OUTBOX_CALLBACK_SECRET when started with that OUTBOX_CALLBACK_SECRET.
# SITE_URL is the origin mailed links point at. Unset, nothing changes.
# See _docs/runbooks/local-email-testing.md.
LOCAL_OUTBOX_API_KEY = "local-outbox"
LOCAL_OUTBOX_CALLBACK_SECRET = "local-outbox-callback-secret"
_local_outbox_url = os.getenv("DTC_LOCAL_OUTBOX_URL", "").strip().rstrip("/")  # noqa: F405
if _local_outbox_url:
    COMMUNITY_BASE = {
        **COMMUNITY_BASE,
        "MAIL_BACKEND": "relay",
        "RELAY_BASE_URL": _local_outbox_url,
        "RELAY_API_KEY": LOCAL_OUTBOX_API_KEY,
        "RELAY_WEBHOOK_SECRET": LOCAL_OUTBOX_CALLBACK_SECRET,
        "SITE_URL": os.getenv("DTC_LOCAL_SITE_URL", "http://localhost:8000")  # noqa: F405
        .strip()
        .rstrip("/"),
    }
    RELAY_NEWSLETTER_API_KEY = LOCAL_OUTBOX_API_KEY
del _local_outbox_url
# D2.2a: the package content source model requires a nonblank webhook
# secret even locally, so local runs fall back to the shared local
# development placeholder; deployed settings keep the env-only boundary
# from ``website.settings.base``.
for _declaration in COMMUNITY_BASE["CONTENT_SOURCES"]:  # noqa: F405
    if not _declaration["webhook_secret"]:
        _declaration["webhook_secret"] = LOCAL_DEVELOPMENT_SECRET_KEY  # noqa: F405
del _declaration
# The Downloads catalogue on a workstation (test transports only); production keeps it off.
DOWNLOADS_CATALOG_ENABLED = env_flag("DOWNLOADS_CATALOG_ENABLED", default=True)  # noqa: F405
