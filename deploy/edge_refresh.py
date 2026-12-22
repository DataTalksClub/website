"""Which CloudFront paths an edge refresh invalidates (intake 29d35506).

``.github/workflows/edge-refresh.yml`` runs after every production promotion
and after every content sync.  It used to invalidate ``/*``: about 25 times a
day the whole datatalks.club edge was thrown away, every public page became a
cold origin miss again, and anonymous origin p95 jumped after each deploy
(527 ms against 186-294 ms before, 8 Dec 2026).

This module narrows the refresh to what can have changed:

* **Never** ``/*``, ``/static/*`` or ``/images/*``.  Static file names carry a
  content hash and image variants carry a digest (``/images/_w/<w>/<digest>/``),
  so a changed file is a new URL and an existing URL never changes.
* **Promotion**: compare the source production served before the promotion
  with the promoted source.  Only a change to what anonymous HTML is made of —
  templates and template tags, the static asset inputs that decide hashed
  names, the dependency lock (shared templates and Django's static pipeline),
  the rendering settings (templates, static, apps, middleware) and the image
  build — refreshes the exact hub pages (``HUB_PATHS``: home, editorial
  pages, section indexes); every other page picks the release up on its
  origin ``s-maxage`` through the edge's stale-while-revalidate window.
  Changes to the Resources route handlers refresh the catalogue and its
  sitemap. Other Python changes, tests,
  CI and docs wait for the page's origin ``s-maxage`` (300-600 s).
* **Content sync**: compare the content repository's last synced commit with
  the synced head and refresh only the URL families those files render
  (articles -> ``/blog*``, FAQ questions -> ``/faq/*`` and so on).

Anything the module cannot classify (no previous source, a failed diff, an
unknown content file) refreshes every HTML document family: that is still a
small fixed list of paths, never ``/*``.

A manual run may also name exact objects (root icons after a change the
release diff no longer touches) with ``--paths``: a space-separated list of
absolute paths with no wildcards, at most 30 entries.  They are validated
like every other path and invalidated in addition to the planned families.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

# Standard library only, like this module: the private-template and settings
# rules are shared so the edge and the origin page cache agree (intake 78b03d11).
from core.render_fingerprint import NON_PRODUCTION_SETTINGS, is_private_template

#: Every public HTML document family the CloudFront function
#: (aws-infra main/edge-live/website-cache.js ``isPublicPath``) lets into the
#: shared anonymous partition.  Private-partition requests are never cached,
#: so nothing else can hold a stale shared HTML copy.  ``*`` is a prefix
#: wildcard and costs one invalidation path.  The top-level ``/<page>.html``
#: permanent redirects are code-owned and are not refreshed (600 s at the edge).
HOME_PATH = "/"
EDITORIAL_PATHS = (
    "/about",
    "/impressum",
    "/newsletter",
    "/privacy",
    "/slack",
    "/sponsors",
    "/terms",
)
BLOG_PATHS = ("/blog*",)
BOOK_PATHS = ("/books*",)
PODCAST_PATHS = ("/podcast*",)
PEOPLE_PATHS = ("/people*",)
ACADEMY_PATHS = ("/academy/*",)
DOCS_PATHS = ("/docs/*",)
FAQ_PATHS = ("/faq/*",)
WIKI_PATHS = ("/wiki*",)
#: Old ``datatalks.club/podwiki/...`` addresses redirect to wiki pages or to
#: the archive copy (content/public_views.py ``podwiki_redirect``).
PODWIKI_ARCHIVE_PATHS = ("/podwiki*",)
RESOURCE_PATHS = ("/resources*", "/sitemaps/main.xml")
HTML_DOCUMENT_PATHS: tuple[str, ...] = (
    HOME_PATH,
    *EDITORIAL_PATHS,
    *ACADEMY_PATHS,
    *BLOG_PATHS,
    *BOOK_PATHS,
    "/courses*",
    *DOCS_PATHS,
    "/events*",
    *FAQ_PATHS,
    *PEOPLE_PATHS,
    *PODCAST_PATHS,
    *RESOURCE_PATHS,
    *WIKI_PATHS,
)
#: Exact hub pages a template or static release refreshes (intake 78b03d11):
#: the home page, the editorial pages and each section's index.  Purging
#: every family made the warm walk all ~2,300 sitemap URLs after each such
#: release (7 walks in 95 minutes on 9 Dec 2026), each a cold origin render.
#: The long tail picks up the release through its origin ``s-maxage`` and the
#: edge's stale-while-revalidate window: one visit after expiry refreshes it.
HUB_PATHS: tuple[str, ...] = (
    HOME_PATH,
    *EDITORIAL_PATHS,
    "/academy/",
    "/blog",
    "/books",
    "/courses",
    "/docs/",
    "/events",
    "/faq/",
    "/people",
    "/podcast",
    "/resources",
    "/wiki",
)

#: Root icon and manifest files served by WhiteNoise from ``core/root_static``
#: (the white-D favicon set).  Browsers request ``/favicon.ico`` without
#: reading HTML, and the link tags carry ``?v=`` versioned URLs, so when these
#: bytes change the edge must drop the old object: the narrow HTML refresh
#: alone leaves visitors on the stale mark (6885-byte old ``/favicon.ico``
#: served after the 6214-byte fix shipped).  Exact object paths only, never
#: ``/*``: each costs one invalidation path and none touches hashed assets.
ROOT_ICON_PATHS: tuple[str, ...] = (
    "/favicon.ico",
    "/favicon.svg",
    "/favicon-16x16.png",
    "/favicon-32x32.png",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
    "/icon-192.png",
    "/icon-512.png",
    "/site.webmanifest",
)

#: Repository files backing ``ROOT_ICON_PATHS``.
_ROOT_ICON_FILES = frozenset(f"core/root_static/{name.lstrip('/')}" for name in ROOT_ICON_PATHS)

#: Path prefixes an invalidation must never touch: hashed release assets and
#: digest-addressed image variants.  A wildcard whose prefix covers one of
#: them (``/*``, ``/s*``, ``/static*``) is refused as well.
FORBIDDEN_PREFIXES = ("/static/", "/images/")


class EdgeRefreshError(ValueError):
    """An invalidation path that would drop hashed assets or the whole edge."""


#: Maximum number of explicit invalidation paths a manual refresh may name.
#: CloudFront bills per path, so a space-separated ``paths`` input stays a
#: short list of exact objects, never a family wildcard.
MAX_EXPLICIT_PATHS = 30


def parse_explicit_paths(value: str) -> list[str]:
    """Split a space-separated path list into validated exact object paths.

    Manual ``workflow_dispatch`` runs name the objects to drop (root icons
    after a file change the release diff no longer touches): every entry must
    be an absolute path with no wildcard, at most ``MAX_EXPLICIT_PATHS`` of
    them.  ``""`` means no explicit paths.
    """

    paths = [path for path in value.split() if path]
    if len(paths) > MAX_EXPLICIT_PATHS:
        raise EdgeRefreshError(f"at most {MAX_EXPLICIT_PATHS} explicit paths, got {len(paths)}")
    for path in paths:
        if not path.startswith("/"):
            raise EdgeRefreshError(f"explicit path must start with '/': {path!r}")
        if "*" in path:
            raise EdgeRefreshError(f"explicit paths must be exact objects: {path!r}")
    return validate_paths(paths)


def validate_paths(paths: Iterable[str]) -> list[str]:
    """Return ``paths`` sorted and de-duplicated, refusing anything too broad."""

    unique = sorted(set(paths))
    for path in unique:
        if not path.startswith("/"):
            raise EdgeRefreshError(f"invalidation path must start with '/': {path!r}")
        if "*" in path[:-1]:
            raise EdgeRefreshError(f"'*' is only allowed at the end of a path: {path!r}")
        wildcard_prefix = path[:-1] if path.endswith("*") else None
        if path.startswith(FORBIDDEN_PREFIXES) or (
            wildcard_prefix is not None
            and any(prefix.startswith(wildcard_prefix) for prefix in FORBIDDEN_PREFIXES)
        ):
            raise EdgeRefreshError(f"refusing to invalidate {path!r}: hashed or whole-edge path")
    return unique


# ---------------------------------------------------------------------------
# Production promotion
# ---------------------------------------------------------------------------

#: Exact files whose change can alter anonymous HTML markup or hashed asset
#: names without touching a template or static directory.
_RELEASE_HTML_FILES = frozenset(
    {
        "Dockerfile",  # collectstatic runs in the image build
        "uv.lock",  # Django, WhiteNoise and the shared community-base templates
        "core/staticfiles.py",  # hashed-name post-processing (CSS minification)
        "website/settings/collectstatic.py",  # the image build's static settings
    }
)
#: Directory prefixes with the same effect.
_RELEASE_HTML_PREFIXES = (
    "assets/",
    "content/docs_assets/",
    "content/faq_assets/",
    "core/root_static/",
)
#: Settings modules count only where a hunk touches a setting that shapes
#: rendered HTML or hashed asset names (see ``settings_diff_changes_html``):
#: most settings changes are database, cache or auth tuning.
SETTINGS_PREFIX = "website/settings/"
_RESOURCE_RELEASE_FILES = frozenset(
    {
        "accounts/services/downloads_catalog.py",
        "accounts/views/downloads.py",
        "content/download_views.py",
        "content/resource_page_settings.py",
    }
)
_RENDERING_SETTING_TOKENS = (
    "STATIC",
    "STORAGES",
    "TEMPLATES",
    "context_processors",
    "INSTALLED_APPS",
    "MIDDLEWARE",
    "WHITENOISE",
)
#: Directory names, at any depth, holding templates, template tags or static
#: asset sources.  Mail templates never reach a page.
_RELEASE_HTML_SEGMENTS = frozenset({"static", "templates", "templatetags"})
_RELEASE_IGNORED_PREFIXES = ("email_templates/", "playwright_tests/", "e2e/", "tests_ci/")
#: Templates rendered only on private surfaces (studio, admin theme, surveys,
#: Slack access, management API, mail) that no public template includes.
#: Their pages live in the CloudFront private partition and are never cached,
#: so a change there needs no refresh.  Their static files still count: a
#: changed hashed name is checked wherever it lives.
_PRIVATE_TEMPLATE_PREFIXES = (
    "onboarding/templates/",
    "slack_access/templates/",
    "studio_courses/templates/",
    "surveys/templates/",
    "templates/email/",
    "templates/management_api/",
    "templates/studio/",
    "templates/unfold/",
)


def _is_test_path(parts: Sequence[str]) -> bool:
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or "test_support" in parts[:-1]
        or name.startswith("test_")
        or name == "conftest.py"
    )


def release_file_changes_html(path: str) -> bool:
    """Whether a changed source file can change anonymous HTML or hashed asset names."""

    if (
        path.startswith(_RELEASE_IGNORED_PREFIXES)
        or path.startswith(_PRIVATE_TEMPLATE_PREFIXES)
        or is_private_template(path)
    ):
        return False
    parts = PurePosixPath(path).parts
    if not parts or _is_test_path(parts):
        return False
    if path in _RELEASE_HTML_FILES or path.startswith(_RELEASE_HTML_PREFIXES):
        return True
    if _RELEASE_HTML_SEGMENTS.intersection(parts[:-1]):
        return True
    # A top-level template directory such as course_platform_templates/.
    if parts[0].endswith("_templates") and len(parts) > 1:
        return True
    return path.endswith(".html")


def settings_diff_changes_html(diff_text: str) -> bool:
    """Whether a ``git diff -U0`` of a settings module touches a rendering setting.

    Git's default hunk header names the closest preceding unindented line, which
    in a settings module is the top-level assignment that holds an edited
    nested line (``@@ -250,0 +251 @@ TEMPLATES = [``), so a change inside the
    ``TEMPLATES`` list is recognised even when the edited line itself is not.
    """

    for line in diff_text.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith(("@@", "+", "-")) and any(
            token in line for token in _RENDERING_SETTING_TOKENS
        ):
            return True
    return False


def _is_settings_module(path: str) -> bool:
    return (
        path.startswith(SETTINGS_PREFIX)
        and path.endswith(".py")
        and path not in _RELEASE_HTML_FILES
        and path not in NON_PRODUCTION_SETTINGS
        and not _is_test_path(PurePosixPath(path).parts)
    )


@dataclass(frozen=True)
class RefreshPlan:
    paths: list[str]
    reason: str
    matched: list[str] = field(default_factory=list)

    def as_json(self) -> str:
        return json.dumps(
            {"paths": self.paths, "reason": self.reason, "matched": self.matched[:20]},
            sort_keys=True,
        )


def plan_release(
    changed_files: Sequence[str] | None,
    settings_diffs: Mapping[str, str | None] | None = None,
) -> RefreshPlan:
    """Refresh plan for a promotion that changed ``changed_files`` (``None``: unknown).

    ``settings_diffs`` maps each changed settings module to its ``git diff -U0``
    text; a module without a diff (``None`` or absent) counts as changing HTML.
    """

    if changed_files is None:
        return RefreshPlan(
            validate_paths([*HTML_DOCUMENT_PATHS, *ROOT_ICON_PATHS]),
            "previous production source unknown; refreshing HTML families and root icons",
        )
    diffs = settings_diffs or {}

    def changes_html(path: str) -> bool:
        if release_file_changes_html(path):
            return True
        if not _is_settings_module(path):
            return False
        diff = diffs.get(path)
        return diff is None or settings_diff_changes_html(diff)

    matched = sorted(path for path in changed_files if changes_html(path))
    icon_paths = sorted(set(changed_files).intersection(_ROOT_ICON_FILES))
    icon_urls = sorted(f"/{PurePosixPath(path).name}" for path in icon_paths)
    if not matched:
        resource_changes = sorted(_RESOURCE_RELEASE_FILES.intersection(changed_files))
        if resource_changes:
            return RefreshPlan(
                validate_paths(RESOURCE_PATHS), "release changes Resources routes", resource_changes
            )
        if icon_urls:
            return RefreshPlan(
                validate_paths(icon_urls),
                "release changes root icons only; refreshing the icon objects",
                icon_paths,
            )
        return RefreshPlan(
            [],
            f"release changes no template, static input, lock or settings file "
            f"({len(changed_files)} files changed); hashed assets are unchanged and "
            f"pages refresh on their origin s-maxage",
        )
    if icon_urls:
        return RefreshPlan(
            validate_paths([*HUB_PATHS, *icon_urls]),
            f"release changes {len(matched)} template/static/build files "
            f"including {len(icon_urls)} root icons; "
            f"refreshing {len(HUB_PATHS)} hub pages and the icon objects, "
            f"the long tail refreshes on its s-maxage",
            matched,
        )
    return RefreshPlan(
        validate_paths(HUB_PATHS),
        f"release changes {len(matched)} template/static/build files; "
        f"refreshing {len(HUB_PATHS)} hub pages, the long tail refreshes on its s-maxage",
        matched,
    )


# ---------------------------------------------------------------------------
# Content sync
# ---------------------------------------------------------------------------

#: Repository files that are never rendered (CI, tooling, docs for authors).
_CONTENT_IGNORED_PREFIXES = (
    ".agents/",
    ".claude/",
    ".github/",
    "faq_automation/",
    "migration/",
    "scripts/",
    "tests/",
)
_CONTENT_IGNORED_FILES = frozenset(
    {
        ".env.example",
        ".gitattributes",
        ".gitignore",
        ".python-version",
        "Makefile",
        "pyproject.toml",
        "uv.lock",
    }
)

#: dtc-content (DataTalksClub/content): top-level entry -> URL families it renders.
#: Articles, episodes and books also appear on the home page and on their
#: authors' and guests' people pages.  ``images/`` needs nothing: a page that
#: shows a new or changed image changes its own file, and the image variant URL
#: carries the file digest.
_DTC_CONTENT_MAP: dict[str, tuple[str, ...]] = {
    "articles": (*BLOG_PATHS, HOME_PATH, *PEOPLE_PATHS),
    "podcasts": (*PODCAST_PATHS, HOME_PATH, *PEOPLE_PATHS),
    "podcast-platforms.yaml": PODCAST_PATHS,
    "books": (*BOOK_PATHS, HOME_PATH, *PEOPLE_PATHS),
    "people": HTML_DOCUMENT_PATHS,
    "downloads": (*RESOURCE_PATHS, "/courses*"),
    "academy": ACADEMY_PATHS,
    "newsletter.yaml": ("/newsletter",),
    "slack.yaml": ("/slack",),
    "tools": ("/tools/*",),
    "images": (),
}
#: dtc-docs (DataTalksClub/docs): documentation pages and their assets render
#: only under /docs/.
_DTC_DOCS_MAP: dict[str, tuple[str, ...]] = {
    "activities": DOCS_PATHS,
    "assets": DOCS_PATHS,
    "courses": DOCS_PATHS,
    "general": DOCS_PATHS,
    "index.md": DOCS_PATHS,
    "touch": DOCS_PATHS,
}
#: dtc-faq (DataTalksClub/faq): questions and their name-addressed images
#: (``/faq/images/<course>/<name>``) render only under /faq/.
_DTC_FAQ_MAP: dict[str, tuple[str, ...]] = {
    "_questions": FAQ_PATHS,
    "images": FAQ_PATHS,
    "assets": FAQ_PATHS,
}
#: dtc-podwiki (DataTalksClub/podwiki): the parser reads only the wiki pages,
#: the knowledge graph, the search corpus, the declared assets and the archived
#: course-wiki and skill notes behind the old ``/podwiki/`` addresses.  The home
#: page shows wiki topic cards, and the graph also files episodes under wiki
#: topics, which podcast and people pages show.
_DTC_PODWIKI_MAP: dict[str, tuple[str, ...]] = {
    "_wiki": (*WIKI_PATHS, HOME_PATH),
    "graph": (*WIKI_PATHS, *PODCAST_PATHS, *PEOPLE_PATHS),
    "search": WIKI_PATHS,
    "assets": WIKI_PATHS,
    "_course_wiki": PODWIKI_ARCHIVE_PATHS,
    "skills": PODWIKI_ARCHIVE_PATHS,
}
#: dtc-main-site (the old datatalksclub.github.io): people profiles show up on
#: people, podcast, article, book, course and event pages alike, so any
#: rendered change there refreshes every HTML family.
_CONTENT_MAPS: dict[str, dict[str, tuple[str, ...]]] = {
    "dtc-content": _DTC_CONTENT_MAP,
    "dtc-docs": _DTC_DOCS_MAP,
    "dtc-faq": _DTC_FAQ_MAP,
    "dtc-main-site": {},
    "dtc-podwiki": _DTC_PODWIKI_MAP,
}


def _content_file_paths(source: str, path: str) -> tuple[str, ...]:
    if path in _CONTENT_IGNORED_FILES or path.startswith(_CONTENT_IGNORED_PREFIXES):
        return ()
    parts = PurePosixPath(path).parts
    mapping = _CONTENT_MAPS.get(source, {})
    if parts[0] in mapping:
        return mapping[parts[0]]
    if len(parts) == 1 and path.endswith(".md"):
        return ()  # README.md, AGENTS.md, CONTRIBUTING.md
    return HTML_DOCUMENT_PATHS


def plan_content(changes: Mapping[str, Sequence[str] | None]) -> RefreshPlan:
    """Refresh plan for content syncs: ``{source: changed files or None if unknown}``."""

    paths: set[str] = set()
    reasons = []
    for source, files in sorted(changes.items()):
        if files is None:
            paths.update(HTML_DOCUMENT_PATHS)
            reasons.append(f"{source}: changed files unknown")
            continue
        source_paths: set[str] = set()
        for path in files:
            source_paths.update(_content_file_paths(source, path))
        paths.update(source_paths)
        reasons.append(f"{source}: {len(files)} files -> {len(source_paths)} paths")
    return RefreshPlan(validate_paths(paths), "; ".join(reasons) or "no content changes")


# ---------------------------------------------------------------------------
# Changed-file discovery
# ---------------------------------------------------------------------------


def _run(command: Sequence[str]) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def git_changed_files(base: str, head: str) -> list[str] | None:
    """Files that differ between two commits of this checkout; ``None`` when unknown."""

    if not base or not head:
        return None
    try:
        output = _run(["git", "diff", "--name-only", "--no-renames", base, head, "--"])
    except (OSError, subprocess.CalledProcessError):
        return None
    return [line for line in output.splitlines() if line]


def git_settings_diffs(base: str, head: str, files: Sequence[str]) -> dict[str, str | None]:
    """``git diff -U0`` of every changed settings module; ``None`` where it fails."""

    diffs: dict[str, str | None] = {}
    for path in files:
        if not _is_settings_module(path):
            continue
        try:
            diffs[path] = _run(["git", "diff", "-U0", "--no-renames", base, head, "--", path])
        except (OSError, subprocess.CalledProcessError):
            diffs[path] = None
    return diffs


def github_changed_files(repository: str, base: str, head: str) -> list[str] | None:
    """Files that differ between two commits of a GitHub repository, either direction."""

    if not base or not head or base == "null":
        return None
    if base == head:
        return []
    files: set[str] = set()
    # A three-dot compare lists only the head side of the merge base; asking
    # both ways covers a force-push or a rollback of the content repository.
    for left, right in ((base, head), (head, base)):
        try:
            output = _run(
                [
                    "gh",
                    "api",
                    "--paginate",
                    f"repos/{repository}/compare/{left}...{right}?per_page=100",
                    "--jq",
                    ".files[]?.filename",
                ]
            )
        except (OSError, subprocess.CalledProcessError):
            return None
        files.update(line for line in output.splitlines() if line)
    return sorted(files)


#: Content source -> GitHub repository (content-sync.yml matrix).
CONTENT_REPOSITORIES = {
    "dtc-content": "DataTalksClub/content",
    "dtc-docs": "DataTalksClub/docs",
    "dtc-faq": "DataTalksClub/faq",
    "dtc-main-site": "DataTalksClub/datatalksclub.github.io",
    "dtc-podwiki": "DataTalksClub/podwiki",
}


def _parse_range(value: str) -> tuple[str, str]:
    base, sep, head = value.partition("..")
    return (base, head) if sep else ("", value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all-html", action="store_true", help="refresh every HTML family")
    group.add_argument("--release", metavar="BASE..HEAD", help="promotion source range")
    group.add_argument(
        "--content",
        metavar="JSON",
        help='content sync ranges, e.g. {"dtc-faq": "<synced>..<head>"}',
    )
    parser.add_argument(
        "--paths",
        metavar="PATHS",
        default="",
        help="space-separated explicit paths to invalidate in addition to "
        "the planned families (exact objects only, no wildcards)",
    )
    args = parser.parse_args(argv)

    if args.all_html:
        plan = RefreshPlan(validate_paths(HTML_DOCUMENT_PATHS), "manual: every HTML family")
    elif args.release is not None:
        base, head = _parse_range(args.release)
        files = git_changed_files(base, head)
        plan = plan_release(files, git_settings_diffs(base, head, files or []))
    else:
        ranges = json.loads(args.content or "{}")
        changes: dict[str, Sequence[str] | None] = {}
        for source, value in ranges.items():
            if not value:
                continue  # this source did not sync in the run
            base, head = _parse_range(str(value))
            repository = CONTENT_REPOSITORIES.get(source)
            changes[source] = github_changed_files(repository, base, head) if repository else None
        plan = plan_content(changes)
    explicit = parse_explicit_paths(args.paths or "")
    if explicit:
        plan = RefreshPlan(
            sorted(set(plan.paths) | set(explicit)),
            f"{plan.reason}; plus {len(explicit)} explicit paths",
        )
    sys.stdout.write(plan.as_json() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
