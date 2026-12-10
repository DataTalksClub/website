"""One digest of what anonymous HTML is made of (intake a76a3764).

The anonymous page cache used to key every stored page by the running release,
so each of the ~20 daily deploys emptied it and the long tail a crawler walks
(books, people, wiki) was a cold render again.  Most releases change Python
behaviour only: the templates, template tags, settings and hashed static names
that make up a page's markup stay byte-identical.  Content-only pages are now
keyed by this fingerprint instead (``core.page_cache``), so they survive such a
deploy; the boot warm-up (``core.page_cache_warm``) then re-renders every page
whose stored copy came from an older release, so Python changes still reach
them within minutes.

The file selection mirrors the edge refresh's rule for "this release changes
anonymous HTML" (``deploy.edge_refresh.release_file_changes_html``, which is
not in the runtime image); ``core.tests.test_render_fingerprint`` pins the two
together.  Static asset sources are represented by the collected manifest,
which already names every asset by a hash of its bytes; without a manifest
(local development, tests) the sources are hashed instead.

Gunicorn computes the digest once in the master (``gunicorn.conf.py``) and
hands it to workers and the warm process through the environment; this module
imports nothing from Django so the master can load it before Django starts.
"""

from __future__ import annotations

import ast
import hashlib
import os
from functools import lru_cache
from pathlib import Path, PurePosixPath

ENVIRONMENT_VARIABLE = "DTC_RENDER_FINGERPRINT"
BASE_DIR = Path(__file__).resolve().parent.parent

#: Exact files whose change can alter anonymous markup or hashed asset names.
RENDER_FILES = frozenset(
    {
        "Dockerfile",
        "uv.lock",
        "core/staticfiles.py",
        "website/settings/collectstatic.py",
    }
)
#: Static asset source directories; replaced by the manifest when one exists.
STATIC_SOURCE_PREFIXES = (
    "assets/",
    "content/docs_assets/",
    "content/faq_assets/",
    "core/root_static/",
)
STATIC_SEGMENT = "static"
TEMPLATE_SEGMENTS = frozenset({"templates", "templatetags"})
IGNORED_PREFIXES = ("email_templates/", "playwright_tests/", "e2e/", "tests_ci/")
#: Templates no cached public page renders or includes: private surfaces
#: (studio, admin theme, surveys, Slack access, management API), the
#: onboarding questionnaire, the signed-in account settings page and mail
#: (intake 78b03d11).  ``core.tests.test_render_fingerprint`` fails if a
#: public template includes or extends one of them.
PRIVATE_TEMPLATE_PREFIXES = (
    "course_platform_templates/accounts/",
    "onboarding/templates/",
    "slack_access/templates/",
    "studio_courses/templates/",
    "surveys/templates/",
    "templates/community_base/mail/",
    "templates/email/",
    "templates/management_api/",
    "templates/studio/",
    "templates/unfold/",
)
#: The sign-in, sign-up, password and welcome pages are account-private; their
#: ``_partials`` are drawn inside public pages' sign-in dialogs and the
#: Resources downloads pages are public, so both stay inputs.
ACCOUNT_TEMPLATE_PREFIX = "accounts/templates/"
ACCOUNT_PUBLIC_PREFIXES = ("accounts/templates/account/downloads/",)
SETTINGS_PREFIX = "website/settings/"
#: Settings modules no production web process loads: tests, local and design
#: review setups, and the worker (it renders no stored page).
NON_PRODUCTION_SETTINGS = frozenset(
    {
        "website/settings/design_review.py",
        "website/settings/development.py",
        "website/settings/local.py",
        "website/settings/local_review.py",
        "website/settings/test.py",
        "website/settings/test_postgres.py",
        "website/settings/worker.py",
    }
)
#: Only settings that shape rendered HTML or hashed asset names are hashed
#: (the same tokens as ``deploy.edge_refresh._RENDERING_SETTING_TOKENS``):
#: database, cache, auth and mail tuning re-keyed every page for nothing.
RENDERING_SETTING_TOKENS = (
    "STATIC",
    "STORAGES",
    "TEMPLATES",
    "context_processors",
    "INSTALLED_APPS",
    "MIDDLEWARE",
    "WHITENOISE",
)
_SKIPPED_DIRECTORIES = frozenset(
    {".git", ".venv", "node_modules", "staticfiles", "__pycache__", "media", ".local-media"}
)
MANIFEST_NAME = "staticfiles.json"


def _is_test_path(parts: tuple[str, ...]) -> bool:
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or "test_support" in parts[:-1]
        or name.startswith("test_")
        or name == "conftest.py"
    )


def is_private_template(path: str) -> bool:
    """Whether ``path`` is a template only private surfaces render."""

    if path.startswith(PRIVATE_TEMPLATE_PREFIXES):
        return True
    return (
        path.startswith(ACCOUNT_TEMPLATE_PREFIX)
        and not path.startswith(ACCOUNT_PUBLIC_PREFIXES)
        and not PurePosixPath(path).name.startswith("_")
    )


def is_settings_module(path: str) -> bool:
    """A production settings module (hashed by its rendering statements only)."""

    return (
        path.startswith(SETTINGS_PREFIX)
        and path.endswith(".py")
        and path not in NON_PRODUCTION_SETTINGS
        and path not in RENDER_FILES
        and not _is_test_path(PurePosixPath(path).parts)
    )


def rendering_settings_source(text: str) -> bytes:
    """The top-level statements of a settings module that name a rendering setting.

    A statement counts whole (an ``if`` block that edits ``MIDDLEWARE``, a
    ``TEMPLATES`` list with its context processors); everything else is left
    out.  A module that does not parse counts whole.
    """

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text.encode("utf-8")
    kept = []
    for statement in tree.body:
        segment = ast.get_source_segment(text, statement) or ""
        if any(token in segment for token in RENDERING_SETTING_TOKENS):
            kept.append(segment)
    return "\n".join(kept).encode("utf-8")


def is_static_source(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return path.startswith(STATIC_SOURCE_PREFIXES) or STATIC_SEGMENT in parts[:-1]


def is_render_input(path: str) -> bool:
    """Whether a repository file can change anonymous HTML or hashed asset names.

    Production settings modules are inputs, but only their rendering
    statements are hashed (``rendering_settings_source``).
    """

    if path.startswith(IGNORED_PREFIXES) or is_private_template(path):
        return False
    parts = PurePosixPath(path).parts
    if not parts or _is_test_path(parts):
        return False
    if path.startswith(SETTINGS_PREFIX) and path.endswith(".py") and path not in RENDER_FILES:
        return is_settings_module(path)
    if path in RENDER_FILES or is_static_source(path):
        return True
    if TEMPLATE_SEGMENTS.intersection(parts[:-1]):
        return True
    if parts[0].endswith("_templates") and len(parts) > 1:
        return True
    return path.endswith(".html")


def _static_manifest(base_dir: Path) -> Path | None:
    root = Path(os.getenv("DTC_STATIC_ROOT") or (base_dir / "staticfiles"))
    manifest = root / MANIFEST_NAME
    return manifest if manifest.is_file() else None


def _file_digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.digest()


def compute(base_dir: Path = BASE_DIR) -> str:
    """Hash every render input under ``base_dir`` (path and bytes), in path order."""

    manifest = _static_manifest(base_dir)
    digest = hashlib.sha256()
    for directory, subdirectories, files in os.walk(base_dir):
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if name not in _SKIPPED_DIRECTORIES and not name.startswith(".")
        )
        for name in sorted(files):
            full = Path(directory) / name
            relative = full.relative_to(base_dir).as_posix()
            if not is_render_input(relative):
                continue
            if manifest is not None and is_static_source(relative):
                continue
            digest.update(relative.encode("utf-8") + b"\0")
            if is_settings_module(relative):
                source = rendering_settings_source(full.read_text(encoding="utf-8"))
                digest.update(hashlib.sha256(source).digest())
            else:
                digest.update(_file_digest(full))
    if manifest is not None:
        digest.update(MANIFEST_NAME.encode("utf-8") + b"\0")
        digest.update(_file_digest(manifest))
    return digest.hexdigest()[:16]


@lru_cache(maxsize=1)
def render_fingerprint() -> str:
    """The digest for this process: the master's, else computed once here."""

    inherited = os.environ.get(ENVIRONMENT_VARIABLE, "").strip()
    if inherited:
        return inherited
    try:
        return compute()
    except OSError:
        return ""
