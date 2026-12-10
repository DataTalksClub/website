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
PRIVATE_TEMPLATE_PREFIXES = (
    "onboarding/templates/",
    "slack_access/templates/",
    "studio_courses/templates/",
    "surveys/templates/",
    "templates/email/",
    "templates/management_api/",
    "templates/studio/",
    "templates/unfold/",
)
SETTINGS_PREFIX = "website/settings/"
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


def is_static_source(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return path.startswith(STATIC_SOURCE_PREFIXES) or STATIC_SEGMENT in parts[:-1]


def is_render_input(path: str) -> bool:
    """Whether a repository file can change anonymous HTML or hashed asset names.

    Settings modules count whole: the edge refresh reads their diff for the
    rendering settings, which a digest cannot do, and over-including only costs
    one cold page cache.
    """

    if path.startswith(IGNORED_PREFIXES) or path.startswith(PRIVATE_TEMPLATE_PREFIXES):
        return False
    parts = PurePosixPath(path).parts
    if not parts or _is_test_path(parts):
        return False
    if path.startswith(SETTINGS_PREFIX) and path.endswith(".py"):
        return True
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
