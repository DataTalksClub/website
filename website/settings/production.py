from django.core.exceptions import ImproperlyConfigured

from core.bootstrap import require_environment

from .base import *  # noqa: F403

require_environment(RUNTIME_ENVIRONMENT, RuntimeEnvironment.PRODUCTION)  # noqa: F405
DEBUG = False
ENVIRONMENT = "production"
# BE-01: the built-in admin and loginas never mount unless an operator turns
# break-glass mode on explicitly for a reviewed emergency window.
ADMIN_BREAK_GLASS = env_flag("DJANGO_ADMIN_BREAK_GLASS", default=False)  # noqa: F405
SECRET_KEY = secure_secret_from_environment()  # noqa: F405
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS")  # noqa: F405
if not ALLOWED_HOSTS:
    missing("DJANGO_ALLOWED_HOSTS")  # noqa: F405
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")  # noqa: F405
if not CSRF_TRUSTED_ORIGINS:
    missing("DJANGO_CSRF_TRUSTED_ORIGINS")  # noqa: F405
if any(not origin.startswith("https://") for origin in CSRF_TRUSTED_ORIGINS):
    raise ImproperlyConfigured("Production requires HTTPS DJANGO_CSRF_TRUSTED_ORIGINS values")
# Account links must resolve on the host that served the request.  CANONICAL_ORIGIN
# stays the public apex so canonical tags consolidate there (spec 02), which is not
# where a staging host serves its own sign-in and verification routes.
ACCOUNT_CANONICAL_ORIGIN = CSRF_TRUSTED_ORIGINS[0]
# The application default stays restrictive. The host-scoped middleware
# allows indexing for eligible public responses on datatalks.club when
# DTC_APEX_CUTOVER=true. Secondary hosts and private responses stay restricted.
NOINDEX = True
APEX_CUTOVER_ENABLED = env_flag("DTC_APEX_CUTOVER", default=False)  # noqa: F405
SOCIAL_PROVIDER_KEEPWARM = env_flag("SOCIAL_PROVIDER_KEEPWARM", default=True)  # noqa: F405
DATABASES = {
    "default": database_from_environment(  # noqa: F405
        environment=RuntimeEnvironment.PRODUCTION,  # noqa: F405
    )
}
_read_database_url = os.getenv("READ_DATABASE_URL", "").strip()  # noqa: F405
if _read_database_url:
    DATABASES["replica"] = database_configuration(  # noqa: F405
        environment=RuntimeEnvironment.PRODUCTION,  # noqa: F405
        database_url=_read_database_url,
        name="READ_DATABASE_URL",
        pool_mode=database_pool_mode(  # noqa: F405
            os.getenv("READ_DATABASE_POOL_MODE"),  # noqa: F405
            "READ_DATABASE_POOL_MODE",
        ),
    )
# Installed with or without a standby (intake 61a4d1af).  Shared caches hold
# model rows pickled by web containers, whose ``_state.db`` is "replica";
# without a router Django sends a related query on such a row to that alias,
# and the worker (no READ_DATABASE_URL) raised ConnectionDoesNotExist on 5 of
# 7 course families every refresh, so signed-in visitors built the family's
# shared public half themselves (8-21 SQL each).  The router answers
# "default" whenever no "replica" alias is configured.
DATABASE_ROUTERS = ["core.db_router.PrimaryReplicaRouter"]

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_REDIRECT_EXEMPT = [r"^health/ready$"]
SECURE_HSTS_SECONDS = 31_536_000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

# Durable jobs run on Relay; the ingress at internal/jobs/run receives callbacks.
COMMUNITY_BASE = {**COMMUNITY_BASE, "JOBS_BACKEND": "relay"}  # noqa: F405
# Enable only in the worker-backed production deployment.
RELAY_JOB_WORKER_HANDOFF = env_flag("RELAY_JOB_WORKER_HANDOFF", default=True)
# The hourly large-payload mail canary runs in production only; the worker
# fires it (``WORKER_LOCAL_SCHEDULES``).  ``MAIL_CANARY_ENABLED=false`` stops it.
MAIL_CANARY_ENABLED = env_flag("MAIL_CANARY_ENABLED", default=True)  # noqa: F405
if APEX_CUTOVER_ENABLED:
    # Background mail and course links have no request host. Use the same
    # apex that the cutover middleware makes public, even during rollout
    # from a container configured with the earlier origin.
    CANONICAL_ORIGIN = "https://datatalks.club"
    PUBLIC_BASE_URL = CANONICAL_ORIGIN
    COMMUNITY_BASE["SITE_URL"] = CANONICAL_ORIGIN

if ACCOUNT_CANONICAL_ORIGIN == "https://datatalks.club":
    # Leave older coursework to operators. An explicit empty override
    # pauses the dated automation in both the web and worker containers.
    COMMUNITY_BASE["COURSEWORK_DEADLINE_START_AT"] = os.getenv(  # noqa: F405
        "COURSEWORK_DEADLINE_START_AT", "2026-12-10T00:00:00Z"
    )

# Anonymous-only full-page cache for public GETs (core.page_cache): the first
# anonymous render of a public page is stored for PAGE_CACHE_TTL_SECONDS and
# later anonymous GETs are served from the shared database-backed cache with
# two cache-table reads and no template render, so gunicorn worker recycles
# and container restarts cannot drop the stored pages.  Credentialed requests
# bypass lookup and store alike, and any database write bumps the shared
# generation once it commits so the next anonymous request after a content
# sync re-renders. The apex policy adds a short shared-cache TTL to eligible
# responses; edge misses use this origin page cache.
ANONYMOUS_PAGE_CACHE_ENABLED = True
