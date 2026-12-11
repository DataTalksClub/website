"""The edge refresh never empties the whole CloudFront edge (intake 29d35506).

``deploy/edge_refresh.py`` plans the invalidation paths for
``.github/workflows/edge-refresh.yml``.  These tests pin that a promotion or a
content sync never invalidates ``/*``, hashed ``/static/`` files or digest
``/images/`` variants; that a release refreshes HTML only when it changes what
pages are made of; and that a content sync refreshes only the URL families its
files render.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from deploy import edge_refresh
from deploy.edge_refresh import (
    HTML_DOCUMENT_PATHS,
    HUB_PATHS,
    MAX_EXPLICIT_PATHS,
    ROOT_ICON_PATHS,
    EdgeRefreshError,
    parse_explicit_paths,
    plan_content,
    plan_release,
    release_file_changes_html,
    settings_diff_changes_html,
    validate_paths,
)

ROOT = Path(__file__).resolve().parents[2]


def workflow(name: str) -> dict[str, Any]:
    return yaml.load(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def test_html_document_paths_never_cover_hashed_assets_or_the_whole_edge() -> None:
    assert validate_paths(HTML_DOCUMENT_PATHS) == sorted(HTML_DOCUMENT_PATHS)
    for path in HTML_DOCUMENT_PATHS:
        prefix = path.rstrip("*")
        assert not "/static/".startswith(prefix) or not path.endswith("*")
        assert not "/images/".startswith(prefix) or not path.endswith("*")
    # CloudFront bills per path beyond 1000 a month; keep the full set small.
    assert len(HTML_DOCUMENT_PATHS) <= 20


@pytest.mark.parametrize(
    "path",
    [
        "/*",
        "/s*",
        "/st*",
        "/static*",
        "/static/*",
        "/static/core/site.0123.css",
        "/i*",
        "/images/*",
        "/images/_w/96/abc/x.webp",
        "courses",
        "/c*s",
    ],
)
def test_validate_refuses_whole_edge_hashed_and_malformed_paths(path: str) -> None:
    with pytest.raises(EdgeRefreshError):
        validate_paths([path])


@pytest.mark.parametrize(
    "changed",
    [
        "templates/core/tour.html",
        "courses/templates/projects/site_gallery.html",
        "course_platform_templates/base.html",
        "core/templatetags/site_shell.py",
        "core/static/core/css/design-system.css",
        "studio_courses/static/studio_courses/editor.js",
        "accounts/templates/account/_sign_in_body.html",
        "templates/public/collection_hub.html",
        "academy/static/academy/app.js",
        "assets/fonts/inter.woff2",
        "content/faq_assets/logo.png",
        "core/root_static/robots.txt",
        "core/staticfiles.py",
        "uv.lock",
        "Dockerfile",
        "website/settings/collectstatic.py",
    ],
)
def test_template_static_lock_settings_and_build_changes_refresh_html(changed: str) -> None:
    assert release_file_changes_html(changed)
    plan = plan_release(["courses/views/course.py", changed])
    # Intake 78b03d11: exact hub pages only, never a family wildcard.
    assert plan.paths == sorted(HUB_PATHS)
    assert plan.matched == [changed]


@pytest.mark.parametrize(
    "changed",
    [
        "courses/views/course.py",
        "core/page_cache.py",
        "accounts/hashers.py",
        "courses/tests/test_course.py",
        "core/tests/templates/fixture.html",
        "playwright_tests/test_home.py",
        "email_templates/welcome.html",
        "templates/studio/courses/edit.html",
        "studio_courses/templates/studio_courses/lesson.html",
        "surveys/templates/surveys/form.html",
        ".github/workflows/edge-refresh.yml",
        "deploy/edge_refresh.py",
        "_docs/runbooks/data-ingest.md",
        "pyproject.toml",
        "conftest.py",
    ],
)
def test_python_ci_test_and_doc_changes_refresh_nothing(changed: str) -> None:
    assert not release_file_changes_html(changed)
    plan = plan_release([changed])
    assert plan.paths == []


# Real hunks: 24bd8a49 (PgBouncer read pool mode) and de12bba7 (a middleware).
DATABASE_SETTINGS_DIFF = """\
diff --git a/website/settings/production.py b/website/settings/production.py
--- a/website/settings/production.py
+++ b/website/settings/production.py
@@ -41,0 +42,4 @@ if _read_database_url:
+        pool_mode=database_pool_mode(  # noqa: F405
+            os.getenv("READ_DATABASE_POOL_MODE"),  # noqa: F405
"""
NESTED_TEMPLATES_DIFF = """\
@@ -250,0 +251 @@ TEMPLATES = [
+                "core.context.site_banner",
"""
STATIC_ROOT_DIFF = """\
@@ -480 +480 @@ WHITENOISE_ROOT = BASE_DIR / "core" / "root_static"
-STATIC_URL = "/static/"
+STATIC_URL = "/assets/"
"""


def test_settings_changes_count_only_when_they_shape_html_or_asset_names() -> None:
    assert not settings_diff_changes_html(DATABASE_SETTINGS_DIFF)
    assert settings_diff_changes_html(NESTED_TEMPLATES_DIFF)
    assert settings_diff_changes_html(STATIC_ROOT_DIFF)
    assert settings_diff_changes_html("@@ -255,0 +256 @@ MIDDLEWARE = [\n+    'x',\n")

    path = "website/settings/production.py"
    assert not release_file_changes_html(path)
    assert plan_release([path], {path: DATABASE_SETTINGS_DIFF}).paths == []
    assert plan_release([path], {path: NESTED_TEMPLATES_DIFF}).matched == [path]
    # No diff available: assume it matters.
    assert plan_release([path], {path: None}).paths == sorted(HUB_PATHS)
    assert plan_release([path]).paths == sorted(HUB_PATHS)
    # Settings tests are never settings modules.
    assert plan_release(["website/settings/tests/test_x.py"]).paths == []


def test_hub_paths_are_exact_section_indexes_without_wildcards() -> None:
    assert validate_paths(HUB_PATHS) == sorted(HUB_PATHS)
    assert all("*" not in path for path in HUB_PATHS)
    assert {"/", "/courses", "/events", "/blog", "/podcast", "/about"} <= set(HUB_PATHS)
    assert len(HUB_PATHS) <= 20


def test_css_only_release_refreshes_hub_pages_not_the_sitemap() -> None:
    plan = plan_release(["core/static/core/css/design-system.css"])
    assert plan.paths == sorted(HUB_PATHS)
    assert not any(path.endswith("*") for path in plan.paths)
    assert "hub pages" in plan.reason


def test_template_release_refreshes_hub_pages_not_the_sitemap() -> None:
    plan = plan_release(["templates/events/detail.html", "events/views.py"])
    assert plan.paths == sorted(HUB_PATHS)
    assert plan.matched == ["templates/events/detail.html"]


def test_content_only_sync_plan_is_unchanged_by_the_hub_rule() -> None:
    # Content syncs still refresh the families their files render.
    assert plan_content({"dtc-content": ["podcasts/s20e01.md"]}).paths == [
        "/",
        "/people*",
        "/podcast*",
    ]
    assert plan_release(["courses/views/course.py"]).paths == []


def test_resource_route_release_refreshes_catalogue_and_main_sitemap_only() -> None:
    changed = "accounts/views/downloads.py"
    plan = plan_release([changed, "courses/views/course.py"])
    assert plan.paths == ["/resources*", "/sitemaps/main.xml"]
    assert plan.matched == [changed]


def test_unknown_previous_source_refreshes_html_families_only() -> None:
    plan = plan_release(None)
    assert plan.paths == sorted([*HTML_DOCUMENT_PATHS, *ROOT_ICON_PATHS])
    assert "/*" not in plan.paths


def test_root_icon_change_refreshes_hub_pages_and_icon_objects() -> None:
    plan = plan_release(["core/root_static/favicon.ico"])
    assert plan.paths == sorted([*HUB_PATHS, "/favicon.ico"])
    assert plan.matched == ["core/root_static/favicon.ico"]

    plan = plan_release(["core/root_static/favicon.svg", "core/root_static/site.webmanifest"])
    assert plan.paths == sorted([*HUB_PATHS, "/favicon.svg", "/site.webmanifest"])

    # A non-icon root file (robots.txt) refreshes hub pages but no icon objects.
    plan = plan_release(["core/root_static/robots.txt"])
    assert plan.paths == sorted(HUB_PATHS)
    assert all(path not in ROOT_ICON_PATHS for path in plan.paths)


def test_content_sync_refreshes_only_the_families_its_files_render() -> None:
    plan = plan_content({"dtc-faq": ["_questions/de-zoomcamp/general/001_q.md", "README.md"]})
    assert plan.paths == ["/faq/*"]

    plan = plan_content({"dtc-docs": ["general/guidelines/promotion.md", "README.md"]})
    assert plan.paths == ["/docs/*"]

    plan = plan_content({"dtc-docs": ["index.md"]})
    assert plan.paths == ["/docs/*"]

    plan = plan_content(
        {"dtc-content": ["articles/2025/25-04-28-x.md", "images/x.png", ".github/workflows/a.yml"]}
    )
    assert plan.paths == ["/", "/blog*", "/people*"]

    plan = plan_content({"dtc-content": ["newsletter.yaml"]})
    assert plan.paths == ["/newsletter"]

    plan = plan_content({"dtc-content": ["downloads/data-engineering-roadmap-tracker.yaml"]})
    assert plan.paths == ["/courses*", "/resources*", "/sitemaps/main.xml"]

    # Images only: the variant URL carries the digest and pages change their own file.
    assert plan_content({"dtc-content": ["images/new.png"]}).paths == []
    assert plan_content({"dtc-faq": []}).paths == []
    assert plan_content({"dtc-docs": ["README.md"]}).paths == []


def test_wiki_sync_refreshes_the_wiki_and_the_pages_its_graph_feeds() -> None:
    # Wiki topic cards are on the home page too.
    plan = plan_content({"dtc-podwiki": ["_wiki/data-engineer-roadmap.md", "README.md"]})
    assert plan.paths == ["/", "/wiki*"]

    # The graph files episodes under wiki topics, which podcast and people pages show.
    plan = plan_content({"dtc-podwiki": ["graph/graph.json", "search/search-corpus.json"]})
    assert plan.paths == ["/people*", "/podcast*", "/wiki*"]

    # Old /podwiki/ addresses are edge-cached redirects to the archived notes.
    plan = plan_content({"dtc-podwiki": ["_course_wiki/x.md", ".github/workflows/a.yml"]})
    assert plan.paths == ["/podwiki*"]


def test_content_sync_sources_compare_their_own_repository() -> None:
    matrix = workflow("content-sync.yml")["jobs"]["sync"]["strategy"]["matrix"]["include"]
    for entry in matrix:
        assert edge_refresh.CONTENT_REPOSITORIES[entry["source"]] == entry["repository"]


def test_unknown_content_changes_fall_back_to_html_families_not_the_whole_edge() -> None:
    for changes in (
        {"dtc-content": ["brand-new-dir/page.md"]},
        {"dtc-content": ["people/alexeygrigorev.md"]},
        {"dtc-content": None},
        {"dtc-main-site": ["_people/alexeygrigorev.md"]},
    ):
        assert plan_content(changes).paths == sorted(HTML_DOCUMENT_PATHS)


def test_release_diff_reads_this_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> str:
        calls.append(list(command))
        return "templates/core/tour.html\ncore/views.py\n"

    monkeypatch.setattr(edge_refresh, "_run", fake_run)
    assert edge_refresh.git_changed_files("a" * 40, "b" * 40) == [
        "templates/core/tour.html",
        "core/views.py",
    ]
    assert calls[0][:3] == ["git", "diff", "--name-only"]
    assert edge_refresh.git_changed_files("", "b" * 40) is None

    def failing_run(command: list[str]) -> str:
        raise subprocess.CalledProcessError(128, command)

    monkeypatch.setattr(edge_refresh, "_run", failing_run)
    assert edge_refresh.git_changed_files("a" * 40, "b" * 40) is None


def test_content_compare_asks_both_directions(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_run(command: list[str]) -> str:
        calls.append(command[3])
        return "articles/a.md\n" if len(calls) == 1 else "podcasts/b.md\n"

    monkeypatch.setattr(edge_refresh, "_run", fake_run)
    files = edge_refresh.github_changed_files("DataTalksClub/content", "aaa", "bbb")
    assert files == ["articles/a.md", "podcasts/b.md"]
    assert calls == [
        "repos/DataTalksClub/content/compare/aaa...bbb?per_page=100",
        "repos/DataTalksClub/content/compare/bbb...aaa?per_page=100",
    ]
    assert edge_refresh.github_changed_files("DataTalksClub/content", "null", "bbb") is None
    assert edge_refresh.github_changed_files("DataTalksClub/content", "bbb", "bbb") == []


def test_cli_skips_sources_that_did_not_sync(capsys: pytest.CaptureFixture[str]) -> None:
    assert edge_refresh.main(["--content", json.dumps({"dtc-content": "", "dtc-faq": ""})]) == 0
    assert json.loads(capsys.readouterr().out)["paths"] == []
    assert edge_refresh.main(["--all-html"]) == 0
    assert json.loads(capsys.readouterr().out)["paths"] == sorted(HTML_DOCUMENT_PATHS)


def test_parse_explicit_paths_accepts_exact_objects_only() -> None:
    assert parse_explicit_paths("") == []
    assert parse_explicit_paths("  ") == []
    assert parse_explicit_paths("/favicon.ico /site.webmanifest") == [
        "/favicon.ico",
        "/site.webmanifest",
    ]
    # Sorted and de-duplicated.
    assert parse_explicit_paths("/site.webmanifest /favicon.ico /favicon.ico") == [
        "/favicon.ico",
        "/site.webmanifest",
    ]
    assert parse_explicit_paths(" ".join(sorted(ROOT_ICON_PATHS))) == sorted(ROOT_ICON_PATHS)


@pytest.mark.parametrize(
    "value",
    [
        "favicon.ico",
        "static/app.css",
        "https://datatalks.club/favicon.ico",
        "/faq/*",
        "/blog*",
        "/*",
        "/static/app.0123.css",
        "/static/*",
        "/images/_w/96/abc/x.webp",
    ],
)
def test_parse_explicit_paths_rejects_relative_wildcard_and_hashed(value: str) -> None:
    with pytest.raises(EdgeRefreshError):
        parse_explicit_paths(value)


def test_parse_explicit_paths_rejects_more_than_the_maximum() -> None:
    with pytest.raises(EdgeRefreshError):
        parse_explicit_paths(" ".join(f"/object-{i}" for i in range(MAX_EXPLICIT_PATHS + 1)))
    assert (
        len(parse_explicit_paths(" ".join(f"/object-{i}" for i in range(MAX_EXPLICIT_PATHS))))
        == MAX_EXPLICIT_PATHS
    )


def test_cli_explicit_paths_join_the_planned_families(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert edge_refresh.main(["--all-html", "--paths", "/favicon.ico /favicon.svg"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "/favicon.ico" in out["paths"]
    assert "/favicon.svg" in out["paths"]
    assert set(HTML_DOCUMENT_PATHS) <= set(out["paths"])
    assert "explicit" in out["reason"]

    # Instead of the planned families: an empty base plan plus explicit paths.
    assert (
        edge_refresh.main(["--content", json.dumps({"dtc-faq": ""}), "--paths", "/favicon.ico"])
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["paths"] == ["/favicon.ico"]

    with pytest.raises(EdgeRefreshError):
        edge_refresh.main(["--all-html", "--paths", "/faq/*"])


def test_edge_refresh_workflow_invalidates_only_the_planned_paths() -> None:
    text = (ROOT / ".github" / "workflows" / "edge-refresh.yml").read_text(encoding="utf-8")
    assert "--paths '/*'" not in text
    steps = workflow("edge-refresh.yml")["jobs"]["invalidate"]["steps"]
    by_name = {step.get("name", step.get("uses", "")): step for step in steps}
    plan = by_name["Plan the invalidation paths"]["run"]
    assert "python3 -m deploy.edge_refresh --content" in plan
    assert "python3 -m deploy.edge_refresh --release" in plan
    invalidate = by_name["Invalidate the planned edge paths"]
    assert "steps.plan.outputs.count != '0'" in invalidate["if"]
    assert "--invalidation-batch" in invalidate["run"]
    assert invalidate["env"]["PATHS"] == "${{ steps.plan.outputs.paths }}"


def test_edge_refresh_workflow_supports_manual_explicit_paths() -> None:
    on = workflow("edge-refresh.yml")["on"]
    paths_input = on["workflow_dispatch"]["inputs"]["paths"]
    assert paths_input["required"] in ("false", False)
    assert "no wildcards" in paths_input["description"]
    steps = workflow("edge-refresh.yml")["jobs"]["invalidate"]["steps"]
    by_name = {step.get("name", step.get("uses", "")): step for step in steps}
    plan = by_name["Plan the invalidation paths"]["run"]
    assert "--paths" in plan
    assert "EXPLICIT_PATHS" in plan


def test_callers_pass_the_ranges_that_scope_the_refresh() -> None:
    promote = workflow("deploy-coolify-prod.yml")["jobs"]
    assert promote["promote"]["outputs"]["previous_source_sha"] == (
        "${{ steps.before.outputs.source_sha }}"
    )
    step_ids = [step.get("id") for step in promote["promote"]["steps"]]
    assert step_ids.index("before") < step_ids.index("promote")
    refresh = promote["edge-refresh"]
    assert refresh["with"]["previous_source_sha"] == (
        "${{ needs.promote.outputs.previous_source_sha }}"
    )
    # A promote job that timed out while its rollout still lands keeps the
    # refresh, gated on production actually serving the certified source.
    assert "needs.promote.result == 'failure'" in refresh["if"]
    assert "always()" in refresh["if"]
    assert refresh["with"]["require_convergence"] == (
        "${{ needs.promote.outputs.status != 'promoted' }}"
    )
    steps = workflow("edge-refresh.yml")["jobs"]["invalidate"]["steps"]
    invalidate = next(s for s in steps if s.get("name") == "Invalidate the planned edge paths")
    assert "steps.settled.outputs.settled != 'false'" in invalidate["if"]

    sync = workflow("content-sync.yml")["jobs"]
    for source in ("dtc_content", "dtc_faq", "dtc_docs", "dtc_podwiki"):
        assert f"range_{source}" in sync["sync"]["outputs"]
        assert (
            f"needs.sync.outputs.range_{source}" in sync["edge-refresh"]["with"]["content_ranges"]
        )


def test_no_other_workflow_or_script_invalidates_the_edge() -> None:
    """Only edge-refresh.yml may call CreateInvalidation, and never with ``/*``.

    A second caller would bypass the planner and its ``validate_paths`` guard,
    so a later "just purge everything" step cannot slip back in elsewhere.
    """

    callers = []
    for pattern in (
        ".github/workflows/*.yml",
        ".github/workflows/*.yaml",
        "deploy/*.sh",
        "deploy/*.py",
        "scripts/**/*.sh",
        "scripts/**/*.py",
    ):
        for path in sorted(ROOT.glob(pattern)):
            text = path.read_text(encoding="utf-8")
            if "create-invalidation" in text or "create_invalidation" in text:
                callers.append(path.relative_to(ROOT).as_posix())
    assert callers == [".github/workflows/edge-refresh.yml"]
    text = (ROOT / ".github" / "workflows" / "edge-refresh.yml").read_text(encoding="utf-8")
    assert "'/*'" not in text and '"/*"' not in text
