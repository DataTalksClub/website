"""Unit tests for ``scripts/ui_deslop_check.py``."""

from __future__ import annotations

import json
from pathlib import Path

from scripts import ui_deslop_check as checker


def _write(tmp_path: Path, rel: str, content: str) -> Path:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_buttons_detector_catches_raw_cta_rogue_variants_and_inline_style(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "templates/core/sample.html",
        """
        <a class="cta cta-primary interactive-lift" href="/go">Raw link</a>
        <button class="cta cta-ink" style="background: black" type="submit">Rogue</button>
        <button class="btn-dark" type="button">Legacy dark</button>
        """,
    )
    _write(
        tmp_path,
        "core/static/core/css/custom.css",
        ".hero .cta-ink { background: #000; }\n",
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons"})
    rules = {(f.path, f.rule) for f in findings}
    assert ("templates/core/sample.html", "raw-cta-element") in rules
    assert ("templates/core/sample.html", "inline-button-style") in rules
    assert ("templates/core/sample.html", "rogue-button-variant") in rules
    assert ("core/static/core/css/custom.css", "rogue-button-variant-css") in rules


def test_buttons_detector_catches_bare_submits_and_bare_btn_class(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "templates/core/submits.html",
        """
        <form method="post">
          <button type="submit">Save</button>
          <button type="submit" class="impersonation-return-button">Back</button>
          <input type="submit" value="Go">
        </form>
        <a class="btn" href="/go">Legacy link</a>
        """,
    )
    _write(
        tmp_path,
        "templates/core/covered.html",
        """
        {% load design_system %}
        {% button "Save" variant="primary" type="submit" %}
        {% include "core/_button.html" with tag="button" type="submit" %}
        <a class="cta cta-primary interactive-lift" href="/go">Raw link</a>
        <button type="button" class="theme-toggle">Toggle</button>
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons"})
    by_path_rule = {(f.path, f.rule) for f in findings}
    assert ("templates/core/submits.html", "non-include-submit-button") in by_path_rule
    assert ("templates/core/submits.html", "rogue-button-variant") in by_path_rule
    covered_rules = {f.rule for f in findings if f.path == "templates/core/covered.html"}
    # The raw .cta link is still exactly one raw-cta-element finding: the
    # canonical usages and the icon toggle must not add non-include findings.
    assert covered_rules == {"raw-cta-element"}


def test_buttons_detector_skips_vendored_shell_and_admin_skin(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "course_platform_templates/base.html",
        '<button type="submit" class="impersonation-return-button">Back</button>\n',
    )
    _write(
        tmp_path,
        "courses/templates/admin/courses/item.html",
        '{% extends "admin/base_site.html" %}\n'
        '<button type="submit" class="admin-save">Save</button>\n',
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons"})
    assert findings == []


def test_scan_skips_the_gitignored_scratch_tree(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".tmp/source-policy-proof-venv/lib/site-packages/pkg/templates/form.html",
        '<button type="submit" style="color: red">Save</button>\n',
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons", "inline_styles"})
    assert findings == []


def test_buttons_detector_ignores_canonical_include_tag_and_button_partial(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "templates/core/_button.html",
        '<a class="cta cta-{{ variant }} interactive-lift" href="{{ href }}">{{ label }}</a>\n',
    )
    _write(
        tmp_path,
        "templates/core/clean.html",
        """
        {% load design_system %}
        {% button label="Explore" href="/courses/" variant="primary" %}
        {% include "core/_button.html" with href="/about" label="About" variant="secondary" only %}
        {# <a class="cta cta-ink" href="/commented">Ignored</a> #}
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons"})
    assert findings == []


def test_buttons_detector_flags_non_interactive_primary_fill(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "core/static/core/css/badges.css",
        """
        .status-pill-live {
          background: var(--green);
          color: #ffffff;
        }
        .review-badge-passed {
          background-color: #2b7a35;
        }
        .status-pill-mint {
          background: var(--mint);
          color: var(--green-ship);
        }
        .cta.is-voted {
          background: var(--green);
        }
        .project-vote-button.is-voted {
          background: var(--green);
        }
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"buttons"})
    by_path_rule = {(f.path, f.rule) for f in findings}
    assert ("core/static/core/css/badges.css", "non-interactive-primary-fill") in by_path_rule
    flagged = [f for f in findings if f.rule == "non-interactive-primary-fill"]
    assert any("status-pill-live" in f.message for f in flagged)
    assert any("review-badge-passed" in f.message for f in flagged)
    # The outline live tone, the tinted mint tone and real voting buttons pass.
    assert not any("status-pill-mint" in f.message for f in flagged)
    assert not any("is-voted" in f.message for f in flagged)


def test_monospace_labels_catches_ui_chrome_and_ignores_code_and_certificates(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "templates/core/page.html",
        """
        <style>
          .section-eyebrow {
            font-family: var(--font-mono);
            text-transform: uppercase;
            letter-spacing: 0.08em;
          }
          .stat-value {
            font-variant-numeric: tabular-nums;
          }
          code, pre, .certificate-id {
            font-family: var(--font-mono);
            text-transform: uppercase;
            letter-spacing: 0.12em;
          }
        </style>
        <span class="font-mono">Badge</span>
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"monospace_labels"})
    rules = [f.rule for f in findings]
    assert "monospace-ui-label" in rules
    assert "uppercase-wide-tracking" in rules
    assert "monospace-template-class" in rules
    assert all("certificate" not in f.message.lower() for f in findings)
    assert all("code, pre" not in f.message.lower() for f in findings)


def test_dashed_dividers_catches_form_action_borders_and_form_hr(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "templates/core/form.html",
        """
        <style>
          .registration-actions { border-top: 1px dashed var(--line); }
          .dropzone-preview { border: 2px dashed var(--line); }
        </style>
        <form method="post">
          <input name="email">
          <hr>
          {% include "core/_button.html" with tag="button" type="submit" label="Join" %}
        </form>
        <hr>
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"dashed_dividers"})
    rules = [f.rule for f in findings]
    assert rules == ["dashed-form-divider", "form-hr-divider"]


def test_hardcoded_stats_catches_numbers_and_ignores_site_stats_and_comments(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "templates/core/stats.html",
        """
        <p>Join 130,000+ learners on Slack.</p>
        <p>Over 100k+ practitioners read our newsletter.</p>
        <p>Join {{ site_stats.slack_members_display }} members.</p>
        {% comment %}Previously said 155,000+ members.{% endcomment %}
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"hardcoded_stats"})
    assert len(findings) == 2
    assert all(f.rule == "hardcoded-community-stat" for f in findings)


def test_inline_styles_catches_html_hacks_and_ignores_svg_and_css_vars(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "templates/core/inline.html",
        """
        <div style="margin-top: 24px; color: red;">Hack</div>
        <div style="--progress: 50%; --delay: 0.2s;">Token binding</div>
        <svg viewBox="0 0 10 10"><path style="fill: none;" d="M0 0h10"/></svg>
        """,
    )
    _write(
        tmp_path,
        "core/templates/accessibility/email.html",
        '<p style="color: #111;">Email body</p>\n',
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"inline_styles"})
    assert len(findings) == 1
    assert findings[0].path == "templates/core/inline.html"
    assert findings[0].rule == "inline-style-attribute"


def test_slop_copy_catches_banned_phrases_and_emdash_captions(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "courses/templates/courses/lesson.html",
        """
        <h2>Module 1 — Getting Started</h2>
        <p>Coming Soon</p>
        <p>Every recorded submission has a timestamp later than 2025-01-01.</p>
        <a href="https://github.com/DataTalksClub/ml">View on GitHub</a>
        <p>Long editorial prose can discuss trade-offs — when needed — in full sentences.</p>
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"slop_copy"})
    rules = {f.rule for f in findings}
    assert rules == {
        "coming-soon-copy",
        "timestamp-slop-copy",
        "view-on-github-course-copy",
        "emdash-ui-caption",
    }


def test_card_spacing_tokens_catches_raw_px_radius_and_shadow(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "core/static/core/css/cards.css",
        """
        .course-card-grid {
          gap: 24px;
          padding: 16px;
          border-radius: 12px;
          box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
        }
        .clean-card-grid {
          gap: var(--space-4);
          padding: var(--space-5);
          border-radius: var(--radius-card);
          box-shadow: var(--shadow-card);
        }
        """,
    )

    findings, _ = checker.scan_repository(tmp_path, categories={"card_spacing_tokens"})
    rules = {f.rule for f in findings}
    assert rules == {"hardcoded-px-card-spacing", "raw-border-radius", "raw-box-shadow"}
    assert all("clean-card-grid" not in f.message for f in findings)


def test_cli_json_summary_path_and_fail_on_findings(tmp_path: Path, capsys: object) -> None:
    _write(
        tmp_path,
        "templates/core/a.html",
        '<a class="cta cta-primary" href="/a">A</a>\n',
    )
    _write(
        tmp_path,
        "templates/other/b.html",
        '<a class="cta cta-primary" href="/b">B</a>\n',
    )

    exit_code = checker.main(
        [
            "--root",
            str(tmp_path),
            "--category",
            "buttons",
            "--path",
            "templates/core/*.html",
            "--summary",
            "--json",
            "--fail-on-findings",
        ]
    )
    assert exit_code == 1
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)
    assert payload["summary"]["scanned_files"] == 1
    assert payload["summary"]["total_findings"] == 1
    assert payload["summary"]["by_category"]["buttons"] == 1
    assert "findings" not in payload
