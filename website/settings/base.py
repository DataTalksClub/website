import os
from pathlib import Path
from typing import Any, NoReturn

from django.core.exceptions import ImproperlyConfigured

from core.bootstrap import (
    RuntimeEnvironment,
    database_configuration,
    database_pool_mode,
    parse_bool,
    parse_environment,
    parse_list,
    parse_secret,
)
from core.cache_backends import cache_configuration
from core.runtime_identity import read_runtime_identity
from website.loginas_policy import can_login_as

from .announcements import (
    announcement_configuration,
    livestream_announcement_configuration,
    livestream_configuration,
)
from .operator_alerts import MAIL_CANARY_ENABLED as MAIL_CANARY_ENABLED
from .operator_alerts import MAIL_CANARY_RECIPIENT as MAIL_CANARY_RECIPIENT
from .operator_alerts import OPS_ALERT_EMAIL as OPS_ALERT_EMAIL
from .operator_alerts import OPS_ALERT_RELAY_SENDER_ID as OPS_ALERT_RELAY_SENDER_ID

BASE_DIR = Path(__file__).resolve().parents[2]

LOCAL_DEVELOPMENT_SECRET_KEY = "dtc-local-only-insecure-secret-key"
TEST_SECRET_KEY = "dtc-tests-only-secret-key-not-for-deployment"
EXAMPLE_SECRET_KEY = "replace-with-a-long-random-local-value"
UNSAFE_SECRET_KEYS = frozenset(
    {
        LOCAL_DEVELOPMENT_SECRET_KEY,
        TEST_SECRET_KEY,
        EXAMPLE_SECRET_KEY,
    }
)


def env_list(name: str, default: str = "") -> list[str]:
    return list(parse_list(name, os.getenv(name, default)))


def env_flag(name: str, default: bool = False) -> bool:
    return parse_bool(name, os.getenv(name), default=default)


def missing(name: str) -> NoReturn:
    raise ImproperlyConfigured(f"Required bootstrap setting {name} is missing")


def secure_secret_from_environment(name: str = "DJANGO_SECRET_KEY") -> str:
    return parse_secret(name, os.getenv(name), forbidden_values=UNSAFE_SECRET_KEYS)


def database_from_environment(
    *,
    environment: RuntimeEnvironment,
) -> dict[str, Any]:
    return database_configuration(
        environment=environment,
        database_url=os.getenv("DATABASE_URL"),
        pool_mode=database_pool_mode(os.getenv("DATABASE_POOL_MODE")),
    )


def sqlite_database_from_environment(
    *,
    environment: RuntimeEnvironment,
    default_path: Path,
) -> dict[str, Any]:
    """Build the local/test SQLite setting without consulting ``DATABASE_URL``."""

    if environment not in {RuntimeEnvironment.LOCAL, RuntimeEnvironment.TEST}:
        raise ImproperlyConfigured("SQLite settings are available only for local and test")
    configured_path = os.getenv("DTC_SQLITE_PATH")
    path = Path(configured_path) if configured_path else default_path
    if not path.is_absolute():
        path = BASE_DIR / path
    path = path.resolve(strict=False)
    if (
        configured_path
        and not Path(configured_path).is_absolute()
        and not path.is_relative_to(BASE_DIR)
    ):
        raise ImproperlyConfigured("Relative DTC_SQLITE_PATH must stay inside the repository")
    return database_configuration(
        environment=environment,
        database_url=None,
        sqlite_fallback=path,
    )


SITE_NAME = "DataTalks.Club"
RUNTIME_ENVIRONMENT = parse_environment(os.getenv("DTC_ENVIRONMENT"))
ENVIRONMENT = RUNTIME_ENVIRONMENT.value
RUNTIME_IDENTITY = read_runtime_identity()
VERSION = RUNTIME_IDENTITY.version
SOURCE_SHA = RUNTIME_IDENTITY.source_sha
IMAGE_DIGEST = RUNTIME_IDENTITY.image_digest
# Python compatibility alias only. Deployed task definitions must not set APP_VERSION.
APP_VERSION = VERSION
DEVELOPMENT_OWNER_LOGIN_ENABLED = RUNTIME_ENVIRONMENT is RuntimeEnvironment.DEVELOPMENT
TEST_PROGRAMMATIC_STAFF_PASSWORD_AUTHENTICATION = False
STUDIO_SESSION_IDLE_SECONDS = int(os.getenv("STUDIO_SESSION_IDLE_SECONDS", "900"))
STUDIO_SESSION_ABSOLUTE_SECONDS = int(os.getenv("STUDIO_SESSION_ABSOLUTE_SECONDS", "28800"))
STUDIO_HIGH_RISK_FRESHNESS_SECONDS = int(os.getenv("STUDIO_HIGH_RISK_FRESHNESS_SECONDS", "900"))
for _studio_timeout_name, _studio_timeout_value in (
    ("STUDIO_SESSION_IDLE_SECONDS", STUDIO_SESSION_IDLE_SECONDS),
    ("STUDIO_SESSION_ABSOLUTE_SECONDS", STUDIO_SESSION_ABSOLUTE_SECONDS),
    ("STUDIO_HIGH_RISK_FRESHNESS_SECONDS", STUDIO_HIGH_RISK_FRESHNESS_SECONDS),
):
    if _studio_timeout_value < 1:
        raise ImproperlyConfigured(f"{_studio_timeout_name} must be at least one second")
CANONICAL_ORIGIN = os.getenv("CANONICAL_ORIGIN", "https://datatalks.club").rstrip("/")
# Where a live event streams when it names no location of its own
# (core.operational_settings.EVENT_DEFAULT_STREAM_URL; the database row wins).
EVENT_DEFAULT_STREAM_URL = os.getenv(
    "EVENT_DEFAULT_STREAM_URL", "https://www.youtube.com/@DataTalksClub/"
).strip()
# IndexNow verification key and post-deploy sitemap ping.  Empty disables both
# the /<key>.txt endpoint (404) and the boot ping; production sets INDEXNOW_KEY
# while dev/staging leave it unset.
INDEXNOW_KEY = os.getenv("INDEXNOW_KEY", "").strip()
INDEXNOW_ENDPOINT = os.getenv("INDEXNOW_ENDPOINT", "https://api.indexnow.org/indexnow").strip()
INDEXNOW_PING_ON_BOOT = env_flag("INDEXNOW_PING_ON_BOOT", default=True)
# Source-managed homework answer keys are injected by the runtime secret boundary.  An empty
# value deliberately fails closed when encrypted curriculum is used without configuration.
COURSE_HOMEWORK_ANSWER_KEYRING = os.getenv("COURSE_HOMEWORK_ANSWER_KEYRING", "")
# GitHub sends this secret in the webhook signature.  It is injected at runtime and is never
# persisted in ContentSource or a durable job payload.
COURSE_REPOSITORY_WEBHOOK_SECRET = os.getenv("COURSE_REPOSITORY_WEBHOOK_SECRET", "")

INSTALLED_APPS = [
    "unfold",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "loginas",
    "management_auth.apps.ManagementAuthConfig",
    "core.apps.CoreConfig",
    "academy.apps.AcademyConfig",
    "slack_access.apps.SlackAccessConfig",
    "onboarding.apps.OnboardingConfig",
    "website.apps.WebsiteConfig",
    "accounts.apps.AccountsConfig",
    # D3.1a: the site-owned accounts extension app. It carries the identity
    # reconciliation state and the identity evidence models that used to be
    # registered under "accounts", so it survives the later shared-User
    # adoption when the rest of the local accounts app is deleted.
    "accounts_ext.apps.AccountsExtConfig",
    "content.apps.ContentConfig",
    "content_sync.apps.ContentSyncConfig",
    "courses.apps.CoursesConfig",
    # D4.1: the shared events app owns the "events" label. The site's
    # former events app is gone; its identity policy and public-record
    # readers live on as the site adapter in the events/ package.
    "community_base.events",
    # D5.1: the shared course platform apps. Nothing serves from these
    # tables until the D5.2 route flip (#415); until then the P6 import
    # (scripts/prod/import_shared_course_platform.py) is their only
    # writer. curriculum must follow the events app: its initial migration
    # depends on the package events chain and Course.instructors targets
    # events.Host.
    "community_base.curriculum",
    "community_base.coursework",
    "community_base.homework_steps",
    "event_qna",
    "event_livestream.apps.EventLivestreamConfig",
    "surveys.apps.SurveysConfig",
    "partners.apps.PartnersConfig",
    "event_registrants",
    "studio.apps.StudioConfig",
    "management_api.apps.ManagementAPIConfig",
    "api.apps.ApiConfig",
    "community_base.jobs",
    "community_base.mail",
    "studio_courses.apps.StudioCoursesConfig",
    # community-base kernel (D0.1a). D1.1 installs the package jobs app: the
    # site's jobs app and django_q are gone and durable intents run on Relay.
    # D1.2a installs the package mail app: nothing sends through it until the
    # D1.2b call-site switch, but its callback ingress and studio routes are
    # live and email_templates/ is its template source of truth.
    "community_base.kernel.apps.KernelConfig",
    "community_base.config",
    "community_base.api",
    "community_base.device_login",
    # D2.1b: package Studio is installed for the route partition and
    # authorizer. The site still renders templates/studio/base.html.
    "community_base.studio",
    # D2.2a: the package content sync engine. Sources and parsers are
    # site owned; nothing serving changes until the D2.2c route cutover.
    "community_base.content_sync",
    # D7.1: the shared knowledge base app stores the wiki and documentation
    # pages the dtc-podwiki and dtc-docs parsers write. The public routes,
    # templates and the knowledge graph stay in `content`; only storage and
    # hierarchy resolution are the package's. The package Studio and public
    # URL modules are deliberately not mounted.
    "community_base.knowledge_base",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "allauth.socialaccount.providers.github",
    "allauth.socialaccount.providers.slack",
    "accounts.linkedin",
]

MIDDLEWARE = [
    # Outermost: per-request phase timing (thread wait, CPU, SQL, Redis) for
    # the access log; it must wrap every other middleware (intake bc7fe144).
    "core.request_phases.RequestPhaseMiddleware",
    "website.cutover.ApexCutoverMiddleware",
    "core.redirect_usage.RedirectUsageLoggingMiddleware",
    # Off unless LEGACY_COURSES_HOST_ROUTING_ENABLED; see website/legacy_courses_host.py.
    "website.legacy_courses_host.LegacyCoursesHostMiddleware",
    # This policy must wrap short-circuits from health, SecurityMiddleware,
    # WhiteNoise, URL resolution, and error handlers.
    "core.middleware.ResponsePolicyMiddleware",
    # Per-request memo dict for catalogue stamps and derived reads.  It wraps
    # everything below (including this policy's own downstream work) and
    # resets at the end of the request, so entries never cross requests.
    "core.middleware.RequestCacheMiddleware",
    "core.home_auth_cache.HomeAuthLifecycleMiddleware",
    # Bound request bodies before parsers, authentication, or domain services.
    "core.middleware.RequestBoundaryMiddleware",
    "management_api.middleware.AdminAPIResponseMiddleware",
    "course_management.middleware.ObservabilityExceptionMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "core.middleware.RequestIdMiddleware",
    # Splits sign-in requests (password POST, OAuth callbacks) into provider,
    # hashing, SQL and session phases in one log line; inert elsewhere.
    "accounts.signin_phases.SignInPhaseMiddleware",
    # A passive timezone save of a zone the server rejects is answered here,
    # before the read-your-own-writes pin and the session lookup can cost a
    # primary statement (intake 3503a4c2).
    "accounts.middleware.PassiveTimezoneRejectionMiddleware",
    "core.db_router.ReadReplicaMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "core.middleware.ReadinessProbeCommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "slack_access.device_approval.StaffApproverDeviceMiddleware",
    "core.home_auth_cache.HomeSessionAuthCacheMiddleware",
    # Labels the viewer class (user/session/anon) for the access log; outside
    # the page cache so cached hits are labelled too.
    "core.access_log_context.AccessLogContextMiddleware",
    # Anonymous-only full-page cache for public GETs.  It sits inside the
    # authentication middleware (so request.user is resolved and credentialed
    # requests bypass) and inside ResponsePolicyMiddleware (so the outer
    # privacy policy still classifies served hits against the live request).
    # Disabled by default; production opts in explicitly.
    # Caps anonymous leaderboard URLs per client with 429 + Retry-After;
    # credentialed requests pass untouched (intake 9da950e8).
    "core.anonymous_rate_limit.AnonymousLeaderboardRateLimitMiddleware",
    "core.page_cache.AnonymousPageCacheMiddleware",
    "accounts.middleware.DurableAccountSessionMiddleware",
    # BE-01: production /admin/ passes only for a break-glass principal.
    "website.admin_gate.BreakGlassAdminGateMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
]

# POST routes that read from the local standby until their first write, like
# a GET (core.db_router).  Only routes whose pre-write reads tolerate the
# standby's few-millisecond lag belong here: the homework step save checks
# the draft revision in its UPDATE on the primary, and submit locks the draft
# in a transaction (always primary).  The timezone preference save reads only
# the session and user before its one UPDATE, and its passive calls usually
# write nothing at all (intake 3503a4c2).  The provider sign-in start POSTs
# read only the session and the provider app before they write the OAuth
# state into the session (intake f4482c77).  The course registration POST
# reads the session, the member and their registrations before its first
# write; a duplicate that slips past a lagging read loses on the unique
# (campaign, address) pair and answers with the existing row, and the
# browser's own previous write pins it to the primary (intake 921b7eb3).
DB_REPLICA_UNTIL_WRITE_URL_NAMES = frozenset(
    {
        "registration_campaign",
        "cohort_homework",
        "cohort_homework_step",
        "homework",
        "homework_step",
        "shared_module_homework",
        "shared_module_homework_step",
        # The Slack join method pages read the member state and the request
        # row before their first write (the intent, the consent record, the
        # join-code redemption); each mutation re-reads under the graph lock
        # on the primary.
        "slack-access:join-vouch",
        "slack-access:join-linkedin",
        "slack-access:join-code",
        # The embedded homework autosave reads the session, user, placement,
        # submission and draft before its one revision-checked UPDATE on the
        # primary; a lagging draft read loses on that UPDATE and answers 409.
        "embedded_homework_answer",
        # The classic cohort homework submit reads the session, user,
        # submission and enrollment before its first write; the submission is
        # re-read on the primary inside the submit transaction, so a lagging
        # standby read can never double-create one.  The module homework form
        # submit is guarded the same way: its per-answer saves are
        # revision-checked UPDATEs and the submit re-reads the draft
        # (SELECT FOR UPDATE) and the submission on the primary.
        # The project vote POST reads the shared scope and the submission
        # before its first write, and its budget decision locks the project
        # and recounts on the primary.  The peer-review add reads the
        # session, cohort, project and both submissions before its
        # get_or_create, which stays unique on (submission, reviewer); the
        # submit and delete re-read their rows under lock on the primary
        # (intake project-pages-speed).  The project submit POST itself stays
        # on the primary: ``core.tests.test_db_router`` pins its path there.
        "cohort_project_list",
        "project_list",
        "cohort_projects_eval_submit",
        "projects_eval_submit",
        "cohort_projects_eval_add",
        "projects_eval_add",
        "cohort_projects_eval_delete",
        "projects_eval_delete",
        "update_timezone_preference",
        "google_login",
        "github_login",
        # The onboarding questionnaire submit reads the session, the member
        # and the campaign, and the confirm click the session and the token's
        # intent, before their first write; a token the standby has not
        # replayed yet is looked up again on the primary (intake 3ce11420).
        # Namespaced: another app's ``start`` or ``confirm`` is unaffected.
        "onboarding:start",
        "onboarding:sent",
        "onboarding:confirm",
        # The Join Slack POST on /slack (route ``slack``) reads the session,
        # the member, the profile and the newsletter checks before its first
        # write (the onboarding intent). The pre-submit application/membership
        # pre-checks are rechecked under the graph lock on the primary, so a
        # lagging read only costs extra work, never a duplicate request or a
        # missed membership.
        "slack",
        # The private Slack access POSTs read the session, user and any
        # pre-validation state from the standby before their first primary
        # write; every mutation re-reads its row under the graph lock on the
        # primary, so a lagging read costs work, never correctness
        # (``slack_access.views.STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES`` plus
        # ``community-slack-entry``, which dispatches POST ``/community/slack/``
        # straight to ``slack_access.views.application``).
        "community-slack-entry",
        "slack-access:application",
        "slack-access:vouch",
        "slack-access:redeem",
        "slack-access:invite",
        # The welcome profile POST reads the session, the member, the profile
        # row and the newsletter checks before its first write (the profile
        # upsert); a profile row the standby has not replayed yet collides on
        # the ``user_id`` unique constraint and is re-read on the primary in
        # ``accounts.views.welcome._save_welcome_form``.
        "account_welcome",
        # The single-event registration POST reads the session, the member,
        # the event, the onboarding check and confirmed-email precheck from the
        # standby before its first primary write; ``register_seat`` locks and
        # enforces ``(event, normalized_email)`` uniqueness on the primary
        # inside ``transaction.atomic()``.
        "public-event-register",
        # The series registration POST reads the series, the member state and
        # the newsletter checks before its first write (the standing row and
        # the batched seats, all inside one transaction, which stays on the
        # primary); a series row the standby has not replayed yet is re-read
        # under lock on the primary inside that transaction.
        "event-series-register",
        # The password sign-in POST reads the session and the member (by pk,
        # already joined to identity and profile) before its first write
        # (the login rate-limit admission). A member row the standby has not
        # replayed yet is at most seconds old; the browser's own signup pins
        # it to the primary for 5 s, and a miss only fails this attempt
        # closed (the member retries). The rate-limit's subject lookup rides
        # along: a lagging read may INSERT a duplicate subject row, which
        # loses on its unique constraint and re-reads the existing one.
        "login",
        # The account settings POST reads the session, the member and the
        # profile row before its first write (the ``preferred_timezone``
        # UPDATE by pk); a profile row the standby has not replayed yet
        # collides on the ``user_id`` unique constraint via
        # ``ensure_learner_profile`` and is re-read on the primary. The
        # member's own previous write pins them to the primary for 5 s.
        "account_settings",
        # The home dismissal POST reads the session and the member from the
        # standby before its single-statement ``UPDATE`` by ``pk`` on the
        # primary; repeat or invalid POSTs perform 0 primary writes, and the
        # member's own previous write pins them to the primary for 5 s.
        "dismiss_home_item",
        # The Q&A API writes read the event, room and session from the standby
        # until their first primary write (intake event-qna-vote-post-get-speed):
        # POST/DELETE .../qna/api/questions/<id>/vote/ and POST
        # .../qna/api/questions/ validate attendance, room and session state on
        # the standby and re-validate the session state and question status
        # inside their single primary data-modifying statement, so a lagging
        # standby read costs work, never a lost vote or a duplicate question.
        "public-event-qna-questions",
        "public-event-qna-vote",
    }
)

# A background thread per Gunicorn worker keeps one HTTPS connection to each
# sign-in provider open (accounts.auth.start_provider_keepwarm).  Production
# turns it on; tests and local runs never reach the providers.
SOCIAL_PROVIDER_KEEPWARM = env_flag("SOCIAL_PROVIDER_KEEPWARM", default=False)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_context": {
            "()": "core.safe_logging.RequestContextFilter",
        },
    },
    "formatters": {
        "safe_json": {
            "()": "core.safe_logging.SafeJsonFormatter",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "safe_json",
            "filters": ["request_context"],
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}

ROOT_URLCONF = "website.urls"
APPEND_SLASH = False
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "course_platform_templates", BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.navigation.account_navigation",
                "accounts.account_entry.account_entry",
                "course_management.context_processors.export_settings",
                "core.context_processors.site_context",
            ]
        },
    }
]
WSGI_APPLICATION = "website.wsgi.application"
ASGI_APPLICATION = "website.asgi.application"

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = ["accounts.backends.DurableAccountBackend"]
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "home"
ACCOUNT_CANONICAL_ORIGIN = CANONICAL_ORIGIN

SITE_ID = 2
# The site's published contact address (the legal pages and the newsletter
# errors already give it).  Account entrances fall back to it when no sign-in
# method is configured, so a visitor is never left without a way to reach us.
SITE_CONTACT_EMAIL = "alexey@datatalks.club"
# Email + password accounts are open to everyone, next to the social
# providers.  An address must be verified before a password login succeeds
# (``mandatory``); the verification, reset and "password changed" emails go
# through the site's package mail (Relay) via ``AccountAdapter.send_mail``.
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
# Social sign-in keeps its own rule: the provider's per-address ``verified``
# flag, checked by ``ConsolidatingSocialAccountAdapter``, is the evidence.
# Without this, the account-level ``mandatory`` above would also stop a
# provider login whose account has no verified ``EmailAddress`` row yet.
SOCIALACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_USER_MODEL_EMAIL_FIELD = "email"
ACCOUNT_FORMS = {
    "login": "accounts.forms.SiteLoginForm",
    "signup": "accounts.forms.SiteSignupForm",
    "reset_password": "accounts.forms.SiteResetPasswordForm",
    "reset_password_from_key": "accounts.forms.SiteResetPasswordKeyForm",
    "set_password": "accounts.forms.SiteSetPasswordForm",
    "change_password": "accounts.forms.SiteChangePasswordForm",
}
# No account enumeration: a signup with a known address shows the same "check
# your email" page and mails the owner an "you already have an account" note;
# a reset request always shows the same "check your email" page.  Nothing is
# mailed to an address with no account.
ACCOUNT_PREVENT_ENUMERATION = True
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
# "Your password was set / changed / reset" notices.
ACCOUNT_EMAIL_NOTIFICATIONS = True
# Sessions persist as they do for a social sign-in; no "remember me" box.
ACCOUNT_SESSION_REMEMBER = True
# A verification link opens a confirm page with a button, so a mail scanner
# that prefetches links cannot confirm (or sign in) on the member's behalf.
ACCOUNT_CONFIRM_EMAIL_ON_GET = False
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = True
ACCOUNT_LOGIN_ON_PASSWORD_RESET = False
ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
ACCOUNT_USER_DISPLAY = "accounts.auth.user_display"
# allauth's built-in throttles (login failures per address and per IP,
# signup and reset requests per IP, confirmation resend cooldown) are kept at
# their defaults.  The login view adds a database-backed per-address limit on
# top, because the default cache is process-local.  Behind a reverse proxy
# the client IP comes from X-Forwarded-For only when the proxy count is set.
ALLAUTH_TRUSTED_PROXY_COUNT = int(os.getenv("ALLAUTH_TRUSTED_PROXY_COUNT", "0"))
# Argon2id at the fastest of OWASP's equal-strength configurations on the
# production CPU: m=7 MiB, t=5, p=1, ~31 ms per verify in the web container
# (accounts/password_hashing.py has the measurements; intake 9faef1b6).
# PBKDF2 hashes, and Argon2 hashes made with Django's default 100 MiB/t=2/p=8
# (~278 ms), keep verifying and are rehashed on the next successful login,
# without logging the member out of other browsers.
PASSWORD_HASHERS = [
    "accounts.password_hashing.OwaspArgon2idPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]
# The stock database session store with fewer primary round trips per write;
# same table and encoding (see accounts/session_store.py).
SESSION_ENGINE = "accounts.session_store"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Course registration is account-owned (`_docs/specs/open-decisions.md` §6,
# `_docs/specs/04-courses-and-cohorts.md`), and the signed-in-home spec §8.3
# turns that decision into a sign-in gate on the campaign form.  The flag is the
# revert lever the spec asks for: the gate is a conversion-path bet, and the
# owner can turn it off on evidence rather than on argument, without a code
# change.  Default on.
REGISTRATION_REQUIRES_ACCOUNT = env_flag("REGISTRATION_REQUIRES_ACCOUNT", default=True)
# Registration lives on the course page `/courses/<family>#register` and the
# campaign URL 301s there (owner decision 2026-12-06).  Off restores the
# standalone campaign page as the registration page -- the revert lever.
REGISTRATION_ON_COURSE_PAGE = env_flag("REGISTRATION_ON_COURSE_PAGE", default=True)
# Phase 2: the retired courses.datatalks.club host. Inert until the operator's switch.
LEGACY_COURSES_HOST_ROUTING_ENABLED = env_flag("LEGACY_COURSES_HOST_ROUTING_ENABLED", default=False)
# Course registration needs a complete learner profile; a profile last saved or
# confirmed longer ago than this asks "Is this still up to date?" first.
LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS = int(
    os.environ.get("LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS", "180")
)
# Operator recipients for the daily registration digest (mirror of CMP's
# registration digest): once a day the new registrations on every campaign are
# counted (confirmed and unconfirmed; application campaigns add their review
# link) and sent to these addresses plus the default below via the
# ``registration-digest-operator`` package mail purpose
# (``courses.registration_digest_jobs``). The service
# normalizes, deduplicates and always retains the default. Admin-configurable
# at runtime through the operator settings surface; the environment is the
# boot-time value.
APPLICATION_NOTIFICATION_OPERATORS = env_list(
    "APPLICATION_NOTIFICATION_OPERATORS",
    default="alexey@datatalks.club",
)
# The owner reviews the closed GenMedia cohort's plan before enabling decisions.
GENMEDIA_NIGHTLY_DECISIONS_ENABLED = env_flag("GENMEDIA_NIGHTLY_DECISIONS_ENABLED")
# Cross-sell after registration (_docs/runbooks/cross-sell.md): how many
# other courses the success page and confirmation email suggest, and campaign
# slugs that are never suggested (in addition to the per-campaign flag).
CROSS_SELL_MAX_SUGGESTIONS = int(os.getenv("CROSS_SELL_MAX_SUGGESTIONS", "3"))
CROSS_SELL_EXCLUDED_CAMPAIGNS = env_list("CROSS_SELL_EXCLUDED_CAMPAIGNS")
ACCOUNT_ADAPTER = "accounts.auth.AccountAdapter"
SOCIALACCOUNT_ADAPTER = "accounts.auth.ConsolidatingSocialAccountAdapter"
# Starting OAuth from a POST form prevents another site from silently
# initiating a sign-in or account-linking flow in the user's browser.
SOCIALACCOUNT_LOGIN_ON_GET = False
# `user:email` is what makes GitHub return the address list with its own
# per-address `verified` flag, which is the only ownership evidence
# `ConsolidatingSocialAccountAdapter` will act on.
#
# `VERIFIED_EMAIL` is deliberately absent.  Setting it makes allauth overwrite
# every address a provider hands back with `verified=True` inside
# `Provider.cleanup_email_addresses`, before any adapter runs — including
# addresses GitHub reports as `verified: false` and the public profile address,
# which anyone may set to anyone else's.  The migration matches roughly 20,000
# imported accounts to their history by email, so that flag would turn "the
# provider vouched for this address" into "the provider mentioned this address"
# and hand one member another member's course record.  Pinned by
# `accounts/tests/test_imported_account_social_matching.py`.
SOCIALACCOUNT_PROVIDERS = {
    "github": {"SCOPE": ["user:email"]},
    "linkedin": {"SCOPE": ["openid", "profile", "email"]},
}
CAN_LOGIN_AS = can_login_as

# The built-in Django admin and the loginas impersonation routes form a second
# management authority outside the Studio capability boundary (audit BE-01).
# They mount only in break-glass mode; production enables it solely through an
# explicit, reviewed DJANGO_ADMIN_BREAK_GLASS environment decision.
ADMIN_BREAK_GLASS = env_flag("DJANGO_ADMIN_BREAK_GLASS", default=True)

UNFOLD = {
    "SITE_HEADER": "DataTalks.Club Django admin",
    "SITE_TITLE": "Django administration",
    "SITE_SYMBOL": "school",
}
SHOW_WRAPPED = False

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = Path(os.getenv("DTC_STATIC_ROOT") or (BASE_DIR / "staticfiles"))
WHITENOISE_ROOT = BASE_DIR / "core" / "root_static"
WHITENOISE_MAX_AGE = 86400
WHITENOISE_MIMETYPES = {".webmanifest": "application/manifest+json"}
# Managed shared-curriculum assets are written through the default storage by
# the schema-2 importer.  Production points MEDIA_ROOT at a durable,
# non-source location via the environment; the default keeps developer bytes
# out of the source tree.
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT") or (BASE_DIR / ".local-media"))
MEDIA_URL = "/media/"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "core.staticfiles.MinifiedCssManifestStaticFilesStorage"},
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = "DataTalks.Club <noreply@datatalks.club>"

# Transactional send policy (RELAY_TRANSACTIONAL_DRY_RUN). The package Relay
# mail backend has no dry-run of its own: when this is true the site
# preference resolver suppresses new package mail requests as "transactional_dry_run"
# (audited SUPPRESSED delivery, no Relay contact). Existing queued deliveries are
# not rechecked. Coolify must supply its own environment flag: dev stays "1",
# while the approved production policy uses "0". ECS safety_environment still
# boots suppressed. See _docs/runbooks/transactional-send-policy.md.
RELAY_TRANSACTIONAL_DRY_RUN = env_flag("RELAY_TRANSACTIONAL_DRY_RUN", default=False)

# Relay API key of client `dtc-newsletter`, the client the newsletter is sent
# from. Relay keys are per client and COMMUNITY_BASE["RELAY_API_KEY"] belongs
# to `dtc-website`, so the site's newsletter pushes (accounts.services.
# newsletter_relay) need their own. Empty: those jobs fail, alert and retry;
# they never fall back to the `dtc-website` key. Set on the production Coolify
# application only. See _docs/architecture/email-audience-merge.md.
RELAY_NEWSLETTER_API_KEY = os.getenv("RELAY_NEWSLETTER_API_KEY", "")

PUBLIC_BASE_URL = CANONICAL_ORIGIN
OBSERVABILITY_ENVIRONMENT = ENVIRONMENT
OBSERVABILITY_EVENT_SCHEMA_VERSION = os.getenv("OBSERVABILITY_EVENT_SCHEMA_VERSION", "1")
OBSERVABILITY_EVENT_BACKENDS = ["log"]
CLOUDWATCH_APP_METRIC_NAMESPACE = os.getenv(
    "CLOUDWATCH_APP_METRIC_NAMESPACE", "CourseManagement/App"
)
CLOUDWATCH_APP_METRIC_REGION = os.getenv("CLOUDWATCH_APP_METRIC_REGION", "")

# Public projection media objects are read through a pluggable store so the 1,253
# release images do not have to be carried in the git working tree.  The default is the
# credential-free, network-free local filesystem backend, so a developer, a tester, and
# an offline checkout all behave the same.  CI test jobs select the deterministic
# ``memory`` fixture backend in the workflow environment; a deployed environment selects
# ``s3`` and is checked for it under production settings.
PUBLIC_MEDIA_STORE_BACKEND = os.getenv("PUBLIC_MEDIA_STORE_BACKEND", "local").strip().lower()
PUBLIC_MEDIA_LOCAL_ROOT = Path(
    os.getenv("PUBLIC_MEDIA_LOCAL_ROOT") or (BASE_DIR / ".local-media" / "public")
)
PUBLIC_MEDIA_S3_BUCKET = os.getenv("PUBLIC_MEDIA_S3_BUCKET", "").strip()
# The media objects sit at the bucket root under ``images/``, which is already the
# leading segment of every projection record key, so no extra prefix is needed.
PUBLIC_MEDIA_S3_PREFIX = os.getenv("PUBLIC_MEDIA_S3_PREFIX", "").strip("/")
PUBLIC_MEDIA_S3_REGION = os.getenv("PUBLIC_MEDIA_S3_REGION", "").strip()
# Optional. Lets a developer point the s3 backend at a local or faked endpoint.
PUBLIC_MEDIA_S3_ENDPOINT_URL = os.getenv("PUBLIC_MEDIA_S3_ENDPOINT_URL", "").strip()
PUBLIC_MEDIA_S3_TIMEOUT_SECONDS = float(os.getenv("PUBLIC_MEDIA_S3_TIMEOUT_SECONDS", "5"))
# Fail-closed size bound. The largest known projection object is 3,022,797 bytes.
PUBLIC_MEDIA_MAX_OBJECT_BYTES = int(
    os.getenv("PUBLIC_MEDIA_MAX_OBJECT_BYTES", str(8 * 1024 * 1024))
)
# Shared on-disk tier for verified originals and WebP variants
# (content/media_disk_tier.py, intake fb007a68).  Production mounts
# MEDIA_ROOT (/data/website-media) into both web replicas and the worker, so
# the tier lives below it by default; the worker fills it and a web replica
# reads it before Redis and S3.  An unset MEDIA_ROOT (a developer checkout)
# leaves the tier off; a missing mount makes every tier call a no-op.
_disk_tier_env = os.getenv("PUBLIC_MEDIA_DISK_TIER_ROOT", "").strip()
PUBLIC_MEDIA_DISK_TIER_ROOT: Path | None = (
    Path(_disk_tier_env)
    if _disk_tier_env
    else (Path(os.environ["MEDIA_ROOT"]) / "image-tier" if os.getenv("MEDIA_ROOT") else None)
)
# Image requests answer from the process's media index and refresh it on a
# background thread instead of rebuilding it inside the request after a sync
# (content.catalogue._MediaIndexHolder, intake fb007a68).
CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH = env_flag(
    "CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH", default=True
)

# Relay recipient-link bridge.  Since D1.2cb the package mail app owns the
# open, click and unsubscribe routes and resolves the Relay base from
# COMMUNITY_BASE["RELAY_BASE_URL"]; the old relay.link_bridge.* runtime
# settings and their environment fallbacks are retired with the bridge client.


NOINDEX = False
APEX_CUTOVER_ENABLED = False
# Anonymous-only full-page cache for public GETs (core.page_cache).  Off by
# default so tests, local development and management commands always render
# live; production opts in explicitly.  Credentialed responses are never
# stored or served regardless of this flag.
ANONYMOUS_PAGE_CACHE_ENABLED = False
# When CACHE_REDIS_URL is configured (e.g. production Coolify containers sharing
# the local website-redis service), both ``default`` and ``anonymous_pages`` use
# the fail-open Redis backend. When unset (local dev, tests), ``default`` stays
# LocMemCache and ``anonymous_pages`` stays DatabaseCache on the table created
# by core migration 0011.
CACHE_REDIS_URL = os.getenv("CACHE_REDIS_URL", "").strip()
QNA_REDIS_URL = os.getenv("QNA_REDIS_URL", "").strip() or CACHE_REDIS_URL
QNA_WEBSOCKETS_ENABLED = env_flag("QNA_WEBSOCKETS_ENABLED", default=bool(QNA_REDIS_URL))
ANONYMOUS_PAGE_CACHE_REDIS_URL = os.getenv("ANONYMOUS_PAGE_CACHE_REDIS_URL", "").strip()
CACHES = cache_configuration(
    default_redis_url=CACHE_REDIS_URL,
    anonymous_pages_redis_url=ANONYMOUS_PAGE_CACHE_REDIS_URL,
    environment=ENVIRONMENT,
)
REQUIRED_BOOTSTRAP_SETTINGS = ("SECRET_KEY", "ALLOWED_HOSTS", "DATABASES")

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
# Keep the cookie host-only. Cross-host course continuity uses explicit
# reauthentication and never broadens the cookie to ``.datatalks.club``.
SESSION_COOKIE_DOMAIN = None
# CMP's preserved loginas/browser flows read Django's CSRF cookie and submit it
# through the standard X-CSRFToken header.
CSRF_COOKIE_HTTPONLY = False

CONTENT_SYNC_MAX_ARCHIVE_BYTES = 400_000_000

# Automated editorial sync (content_sync/ci_trigger.py). The caller proves its
# identity with a GitHub Actions OIDC token, so there is no shared secret: only
# the content-sync workflow on this repository's main branch, identified by the
# immutable repository id as well as its name, may read the sync state or run a
# sync. See _docs/runbooks/data-ingest.md section 10.3.
CONTENT_SYNC_CI = {
    "audience": "https://datatalks.club/api/content-sync/ci/",
    "repository": "DataTalksClub/website",
    "repository_id": 1326548167,
    "workflow_path": ".github/workflows/content-sync.yml",
    "ref": "refs/heads/main",
    "events": ("schedule", "workflow_dispatch", "repository_dispatch"),
    "sources": ("dtc-content", "dtc-faq", "dtc-docs", "dtc-podwiki"),
}

# community-base kernel declarations (D0.1a). JOBS_BACKEND and MAIL_BACKEND name
# the intended Relay direction but install nothing: no Relay contact, no jobs or
# mail adoption, and no credentials. Settings writers stay site-owned until the
# D0.1b/D0.1c adoption cards. The declared keys carry heterogeneous value types
# (strings, numbers, the D2.2a source declarations); ``community_base.kernel.conf``
# validates each key, so the mapping is typed permissively on purpose.
COMMUNITY_BASE: dict[str, Any] = {
    "SITE_KEY": "dtc",
    "COURSEWORK_DEADLINE_BACKEND": "courses.services.deadline_automation.DeadlineBackend",
    "COURSEWORK_REMINDER_BACKEND": "courses.services.deadline_reminders.ReminderBackend",
    "COURSEWORK_DEADLINE_START_AT": os.getenv("COURSEWORK_DEADLINE_START_AT", ""),
    "COURSEWORK_CERTIFICATE_REISSUE_BACKEND": (
        "courses.services.certificate_unification.DTCertificateReissueBackend"
    ),
    "ACCESS_POLICY": "community_base.kernel.access.RegisteredOnlyPolicy",
    "JOBS_BACKEND": "relay",
    "JOBS_DEFERRED_HANDLERS": (
        "coursework.deadline_action",
        "coursework.deadline_reminder",
        "courses.scoring.homework",
        "courses.scoring.homework_notify",
        "courses.scoring.project",
    ),
    "MAIL_BACKEND": "relay",
    "STUDIO_TITLE": "DataTalks.Club Studio",
    "STUDIO_AUTHORIZER": "studio.auth.package_studio_authorizer",
    "SERVICE_ANNOUNCEMENT_ADAPTER": "studio.announcement_adapter.DtcAnnouncementAdapter",
    # Admin CLI device login (community_base.device_login): approval mints a
    # management credential with the course-launch scopes, so the CLI works
    # like a Studio-issued scoped token. Only launch managers approve: the
    # site_admin role carries courses.manage_course_launch, and bare
    # is_staff/superuser never bypass the registry.
    "DEVICE_LOGIN_TOKEN_MINTER": "management_auth.device_login.mint_device_credential",
    "DEVICE_LOGIN_ADMIN_CHECK": "management_auth.device_login.is_device_login_admin",
    # D4.1: canonical event routes carry the public ID, as they always
    # have on this site; slug-only spellings redirect.
    "EVENT_URL_STYLE": "public_id",
    "EVENT_ENROLLMENT_GATE": "events.series_registration.may_enroll_series_member",
    "EVENT_ENROLLMENT_SEATER": "events.series_registration.seat_series_member",
    "EVENT_SERIES_AUDIENCE_PROVIDER": "events.series_mail.course_audience",
    "EVENT_AUDIENCE_INVITATION_MAILER": "events.series_mail.invite_course_recipients",
    # Speakers are package Host rows; the site people catalogue owns
    # their profile pages, so the package resolves the path through
    # this hook at read time instead of storing a copy.
    "HOST_PROFILE_RESOLVER": "events.identity.host_profile_url",
    # D1.1: the jobs half goes live. Durable intents submit to Relay and the
    # signed ingress at internal/jobs/run receives the callbacks; the client
    # values come from the deployment environment and the run-due/sweep
    # schedules sync through manage.py sync_relay_schedules.
    "SITE_URL": CANONICAL_ORIGIN,
    # D1.2a: email_templates/ in the repository is the source of truth for the
    # DTC mail purposes; the ses_local renderer reads it and the deploy's
    # import_mail_templates step mirrors it into the Relay catalog.
    "MAIL_TEMPLATE_DIR": str(BASE_DIR / "email_templates"),
    # ...and reads each body through the loader that expands the shared
    # ``{: .button}`` call to action, exactly as the catalog import does.
    "MAIL_TEMPLATE_OVERRIDE_LOADER": "core.mail_templates.override_loader",
    # D1.2ca: the three category opt-outs are fields on the site user and
    # the resolver reads them directly; the remote Datamailer store is gone.
    "MAIL_PREFERENCE_RESOLVER": ("course_management.mail_preferences.resolve_mail_preference"),
    # A durable delivery pins the catalog version it renders. Relay assigns
    # the numbers at publish time, so import_mail_templates records them and
    # this resolver reads its rows; without it every send pins the package's
    # unresolved default 1 and Relay validates against a retired template.
    "MAIL_TEMPLATE_VERSION_RESOLVER": "core.mail_templates.published_version",
    # Relay renders a missing name as "", and the package's Relay backend
    # sends only the delivery's stored context: the deliver job runs this
    # hook for every delivery so user_name and site_name reach every
    # template ("Hi there," when the recipient has no name on record).
    "MAIL_CONTEXT_RESOLVER": "core.mail_context.resolve_mail_context",
    "RELAY_BASE_URL": os.getenv("RELAY_BASE_URL", ""),
    "RELAY_API_KEY": os.getenv("RELAY_API_KEY", ""),
    "RELAY_WEBHOOK_SECRET": os.getenv("RELAY_WEBHOOK_SECRET", ""),
    # Scope of every service-announcement batch request; both are required at
    # submission time (an unset one fails the job closed before any request).
    # The website's documented gateway scope (_docs/runbooks/event-cli.md §7);
    # the existing RELAY_API_KEY authorizes it. A transient batch creates no
    # membership or subscription.
    "RELAY_AUDIENCE": os.getenv("RELAY_AUDIENCE", "dtc"),
    "RELAY_CLIENT": os.getenv("RELAY_CLIENT", "dtc-website"),
    # Bound on one GitHub source tarball, applied twice by the engine: to the
    # compressed bytes streamed to disk and to the summed size of the regular
    # files extracted from it. The package default (100 MB) is below the two
    # image-heavy editorial repositories; measured 2026-11-17 the content repo
    # archive is 150 MB compressed / 170 MB extracted and the main-site repo
    # 154 MB / 176 MB, so a normal sync refused both. 400 MB keeps a 2x growth
    # margin over the largest while still capping untrusted input; peak scratch
    # disk per sync is about three times the extracted size (archive, extracted
    # tree, immutable snapshot). Raise it in review, from a fresh measurement,
    # never at the command line. See _docs/runbooks/data-ingest.md section 10.3.
    "CONTENT_SYNC_MAX_ARCHIVE_BYTES": CONTENT_SYNC_MAX_ARCHIVE_BYTES,
    # D2.2a: declared GitHub content sources. Secrets are injected at
    # runtime and never persisted; sync reads immutable checkouts and the
    # webhook verifies signatures.
    "CONTENT_SOURCES": [
        {
            "slug": "dtc-content",
            "repo_name": "DataTalksClub/content",
            "webhook_secret": os.getenv("CONTENT_SYNC_WEBHOOK_SECRET_DTC_CONTENT", ""),
            "max_files": 4000,
        },
        {
            "slug": "dtc-main-site",
            "repo_name": "DataTalksClub/datatalksclub.github.io",
            "webhook_secret": os.getenv("CONTENT_SYNC_WEBHOOK_SECRET_DTC_MAIN_SITE", ""),
            "max_files": 4000,
        },
        {
            "slug": "dtc-docs",
            "repo_name": "DataTalksClub/docs",
            "webhook_secret": os.getenv("CONTENT_SYNC_WEBHOOK_SECRET_DTC_DOCS", ""),
            "max_files": 4000,
        },
        {
            "slug": "dtc-faq",
            "repo_name": "DataTalksClub/faq",
            "webhook_secret": os.getenv("CONTENT_SYNC_WEBHOOK_SECRET_DTC_FAQ", ""),
            "max_files": 4000,
        },
        {
            "slug": "dtc-podwiki",
            "repo_name": "DataTalksClub/podwiki",
            "webhook_secret": os.getenv("CONTENT_SYNC_WEBHOOK_SECRET_DTC_PODWIKI", ""),
            "max_files": 4000,
        },
    ],
}

# Announcement transports are opt-in and remain simulated outside production.

(
    COURSE_ANNOUNCEMENTS_ENABLED,
    COURSE_TELEGRAM_BOT_TOKEN,
    COURSE_TELEGRAM_DESTINATIONS,
    COURSE_SLACK_DAPIER_URL,
    COURSE_SLACK_DAPIER_TOKEN,
    COURSE_SLACK_DAPIER_CONNECTION,
) = announcement_configuration(os.environ)

# Event livestream automation talks to Dapier's typed livestream endpoint.
# Unset URL/token keeps automation inert (rows report not_configured).
# AUTO_DEFAULT_ENABLED gates the durable default for newly published eligible
# Zoom events (default off until the protected rehearsal passes); the Academy
# playlist id/enabled pair is reversible without a deploy (empty id disables).
(
    EVENT_LIVESTREAM_DAPIER_URL,
    EVENT_LIVESTREAM_DAPIER_TOKEN,
    EVENT_LIVESTREAM_DAPIER_AGENT,
    EVENT_LIVESTREAM_YOUTUBE_CONNECTION,
    EVENT_LIVESTREAM_ZOOM_CONNECTION,
    EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED,
    EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID,
    EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED,
) = livestream_configuration(os.environ)
# The pre-start announcement in DTC #announcements: on by default, one
# channel, delivered through the Dapier ``slack`` connection named here,
# checked through the livestream Dapier endpoint above, and only from the
# site whose own URL is the public one.
(
    EVENT_LIVESTREAM_ANNOUNCE_ENABLED,
    EVENT_LIVESTREAM_ANNOUNCE_CHANNEL,
    EVENT_LIVESTREAM_SLACK_CONNECTION,
    EVENT_LIVESTREAM_ANNOUNCE_SITE_URL,
) = livestream_announcement_configuration(os.environ)
_DTC_OWNER_EMAIL = "alexey.s.grigoriev@gmail.com"
# Matches the existing private organizer calendar's verified staff sign-in.
EVENT_LIVESTREAM_HOST_EMAIL = os.getenv("EVENT_LIVESTREAM_HOST_EMAIL", _DTC_OWNER_EMAIL).strip()

# Personal staff approval uses the owner's verified platform address.
SLACK_STAFF_APPROVER_EMAIL = os.getenv("SLACK_STAFF_APPROVER_EMAIL", _DTC_OWNER_EMAIL).strip()

# Provider secrets are resolved only at the Slack boundary, never persisted in content.
SLACK_INVITE_URL = os.getenv("SLACK_INVITE_URL", "")
SLACK_MONITOR_TOKEN = os.getenv("SLACK_MONITOR_TOKEN", "")
SLACK_WORKSPACE_ID = os.getenv("SLACK_WORKSPACE_ID", "")
SLACK_JOIN_FEED_SILENCE_MINUTES = max(1, int(os.getenv("SLACK_JOIN_FEED_SILENCE_MINUTES", "60")))
# Moderator ban queue credentials for the website client.
MOD_API_URL = os.getenv("MOD_API_URL", "").strip()
MOD_API_TOKEN = os.getenv("MOD_API_TOKEN", "").strip()

# The consent text version every Academy signup records (academy.signups); it
# changes only together with the Academy privacy notice.
ACADEMY_CONSENT_VERSION = "2026-11-13.v1"
# The version of the newsletter agreement an event registration records ("I
# agree to subscribe to the newsletter (you can unsubscribe at any time)",
# required to register); it changes together with that text and the privacy
# notice.
EVENT_NEWSLETTER_CONSENT_VERSION = "2026-11-25.v1"
# The version of the signup-onboarding email consent ("you'll receive emails
# about your course and the DataTalks.Club community, the weekly newsletter;
# unsubscribe anytime", pre-ticked, confirmed by an emailed link); it changes
# together with that text and the privacy notice.
SIGNUP_NEWSLETTER_CONSENT_VERSION = "2026-11-26.v1"

# Certificate generation.  Rendering goes through the private Banner Generator
# (AI-Shipping-Labs/banner-generator Lambda Function URL, bearer token).  Published PDFs/PNGs are
# written to each course's CertificateTemplate.s3_bucket with the dedicated credentials below
# (the ``zoomcamp-certificate-publisher`` role/user); blank falls back to the default boto3 chain.
BANNER_GENERATOR_URL = os.getenv("BANNER_GENERATOR_URL", "").strip()
BANNER_GENERATOR_TOKEN = os.getenv("BANNER_GENERATOR_TOKEN", "").strip()
BANNER_GENERATOR_TIMEOUT_SECONDS = float(os.getenv("BANNER_GENERATOR_TIMEOUT_SECONDS", "90"))
CERTIFICATE_AWS_ACCESS_KEY_ID = os.getenv("CERTIFICATE_AWS_ACCESS_KEY_ID", "").strip()
CERTIFICATE_AWS_SECRET_ACCESS_KEY = os.getenv("CERTIFICATE_AWS_SECRET_ACCESS_KEY", "").strip()
CERTIFICATE_AWS_REGION = os.getenv("CERTIFICATE_AWS_REGION", "eu-west-1").strip()
# Optional write-back of issued URLs to the legacy CMP (courses.datatalks.club); CLI-only.
CMP_BASE_URL = os.getenv("CMP_BASE_URL", "https://courses.datatalks.club").strip().rstrip("/")
CMP_STAFF_API_TOKEN = os.getenv("CMP_STAFF_API_TOKEN", "").strip()
# The categorized Resources catalogue and its confirmed email download flow.
DOWNLOADS_CATALOG_ENABLED = env_flag("DOWNLOADS_CATALOG_ENABLED", default=True)
# The ungated PDF and optional newsletter signup are available only when
# the catalogue and this gate are both explicitly disabled.
DOWNLOADS_GATE_LEGACY_PDF = env_flag("DOWNLOADS_GATE_LEGACY_PDF", default=True)
