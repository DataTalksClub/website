"""On-demand UI de-slop static analyzer for DataTalksClub/website.

Zero-Django-boot pure-Python scanner over HTML templates and CSS stylesheets
that surfaces recurring UI slop patterns:

1. ``buttons`` — raw ``.cta`` anchor/button markup bypassing ``core/_button.html``
   / ``{% button %}``, rogue button variants (``cta-ink``, ``btn-dark``, bare
   ``btn`` in a class attribute, etc.), inline styles on buttons, submit
   controls (``<button type="submit">``, ``<input type="submit|button|image">``)
   that bypass the canonical include, and non-interactive status/badge/pill/chip
   selectors styled with the primary button fill.
2. ``monospace_labels`` — ``monospace`` / ``font-mono`` / ``tabular-nums`` and
   uppercase + wide ``letter-spacing`` (>= 0.05em) UI labels outside code or
   certificate art.
3. ``dashed_dividers`` — dashed borders on form/action wrappers and stray ``<hr>``
   dividers inside ``<form>`` blocks.
4. ``hardcoded_stats`` — hardcoded community counts (``130,000+``, ``155,000+``,
   ``100,000+``, ``100k+``, etc.) instead of ``site_stats.*``.
5. ``inline_styles`` — inline ``style="..."`` layout/color/font overrides in
   HTML templates (ignoring SVG primitives and pure ``--*`` CSS custom-property
   bindings).
6. ``slop_copy`` — banned/slop UI copy tells (``"Coming Soon"``,
   ``"Every recorded submission has a timestamp later than"``,
   ``"View on GitHub"`` on course templates, and em-dash clutter in short UI
   captions/labels/headings).
7. ``card_spacing_tokens`` — hardcoded ``px`` gaps/margins/padding inside card
   and grid rules instead of ``--space-*`` tokens, plus raw ``border-radius``
   and ``box-shadow`` values bypassing design tokens.

Run on demand::

    uv run python scripts/ui_deslop_check.py --summary
    uv run python scripts/ui_deslop_check.py --category buttons --path "templates/core/*"
    uv run python scripts/ui_deslop_check.py --json
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]

CATEGORIES: Final[tuple[str, ...]] = (
    "buttons",
    "monospace_labels",
    "dashed_dividers",
    "hardcoded_stats",
    "inline_styles",
    "slop_copy",
    "card_spacing_tokens",
)

SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        # Gitignored scratch space: CI builds throwaway virtualenvs here
        # (.tmp/source-policy-proof-venv) whose third-party HTML is not ours.
        ".tmp",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "staticfiles",
        "htmlcov",
        "e2e",
        "migrations",
    }
)

#: Paths skipped globally (vendored/generated/mail-only assets).
SKIP_PATH_FRAGMENTS: Final[tuple[str, ...]] = (
    "content/faq_assets/",
    "templates/community_base/mail/",
    "/mail/",
    "node_modules/",
    "vendor/",
)

#: Email templates where inline styles are required by email clients.
EMAIL_TEMPLATE_MARKERS: Final[tuple[str, ...]] = (
    "accessibility/email.html",
    "_email.html",
    "/emails/",
)

CANONICAL_BUTTON_TEMPLATE: Final[str] = "templates/core/_button.html"

# --- Comment stripping (preserving line breaks for accurate line numbers) ---

_DJANGO_BLOCK_COMMENT_RE = re.compile(
    r"\{%\s*comment(?:\s+[^%]*)?%\}.*?\{%\s*endcomment\s*%\}",
    re.DOTALL | re.IGNORECASE,
)
_DJANGO_LINE_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_STYLE_BLOCK_RE = re.compile(
    r"<style\b[^>]*>(.*?)</style>",
    re.DOTALL | re.IGNORECASE,
)
_SCRIPT_BLOCK_RE = re.compile(
    r"<script\b[^>]*>.*?</script>",
    re.DOTALL | re.IGNORECASE,
)

# --- Detector patterns ---

_RAW_CTA_TAG_RE = re.compile(
    r"<(?P<tag>a|button)\b(?P<attrs>[^>]*?\bclass\s*=\s*['\"][^'\"]*\bcta\b[^'\"]*['\"][^>]*)>",
    re.DOTALL | re.IGNORECASE,
)
_ROGUE_BUTTON_CLASS_RE = re.compile(
    r"\b(cta-ink|btn-dark|btn-primary|btn-secondary|btn-outline-[a-z0-9-]+)\b",
    re.IGNORECASE,
)
#: A bare ``btn`` Bootstrap base class, scoped to ``class="..."`` attributes so
#: hyphenated ids (``resend-verification-btn``) and JS locals (``var btn``)
#: never match.  Like the rogue classes above, it must become a canonical
#: ``variant=`` instead.
_BARE_BTN_CLASS_ATTR_RE = re.compile(
    r"""\bclass\s*=\s*['"][^'"]*(?<![\w-])btn(?![\w-])[^'"]*['"]""",
    re.IGNORECASE,
)
#: A submit control that bypasses the canonical button include entirely: no
#: ``.cta`` class (those are already reported as ``raw-cta-element``) and no
#: ``btn-`` rogue class (reported as ``rogue-button-variant``), just a bare
#: ``<button type="submit">`` or ``<input type="submit|button|image">``.
_SUBMIT_BUTTON_TAG_RE = re.compile(
    r"<button\b(?P<attrs>[^>]*?)>",
    re.DOTALL | re.IGNORECASE,
)
_SUBMIT_TYPE_ATTR_RE = re.compile(
    r"""\btype\s*=\s*(?P<quote>['"]?)\s*submit\s*(?P=quote)(?![\w-])""",
    re.IGNORECASE,
)
_INPUT_SUBMIT_TAG_RE = re.compile(
    r"<input\b(?P<attrs>[^>]*?)>",
    re.DOTALL | re.IGNORECASE,
)
_INPUT_SUBMIT_TYPE_ATTR_RE = re.compile(
    r"""\btype\s*=\s*(?P<quote>['"]?)\s*(?:submit|button|image)\s*(?P=quote)(?![\w-])""",
    re.IGNORECASE,
)
_COVERED_BUTTON_CLASS_RE = re.compile(
    r"""\bclass\s*=\s*['"][^'"]*(?:\bcta\b|\bbtn\b|btn-|cta-ink|dk-button)[^'"]*['"]""",
    re.IGNORECASE,
)
#: Templates where a submit control can never go through ``core/_button.html``:
#: the vendored adopted shell (byte-pinned to upstream, renders nothing) and
#: Django-admin-skinned templates (no design-system CSS, ``class="button"`` is
#: the admin's own token).
_SUBMIT_SKIP_FRAGMENTS: Final[tuple[str, ...]] = (
    "course_platform_templates/base.html",
    "/admin/",
)
#: A non-interactive status/badge/pill/chip selector reusing the primary button
#: fill (``background: var(--green)``).  The shared ``.status-pill-live`` tone
#: used to do exactly this, so next to a real ``.cta-primary`` a "Passed" or
#: "Next deadline" pill read as a button that goes nowhere (owner 2026-12-11);
#: the live tone is now the transparent ``--green-text`` outline.  Interactive
#: selectors (``.cta``, buttons, filter pills, vote controls) keep their fill.
_NONINTERACTIVE_PILL_SELECTOR_RE = re.compile(
    r"\.[a-z0-9_-]*?(?:status-pill|cb-badge|badge|chip)(?![a-z0-9])",
    re.IGNORECASE,
)
_INTERACTIVE_SELECTOR_HINT_RE = re.compile(
    r"cta|pill-button|filter-pill|cb-button|-button\b|\bbutton\b|"
    r"is-active|is-voted|\[aria-|:(?:hover|active|focus)",
    re.IGNORECASE,
)
_PRIMARY_FILL_RE = re.compile(
    r"background(?:-color)?\s*:\s*(?:var\(--green\)|#2b7a35\b)",
    re.IGNORECASE,
)
_INLINE_STYLE_ATTR_RE = re.compile(
    r"<(?P<tag>[a-zA-Z][a-zA-Z0-9:-]*)\b(?P<before>[^>]*?)\bstyle\s*=\s*(?P<quote>['\"])(?P<val>.*?)(?P=quote)",
    re.DOTALL | re.IGNORECASE,
)
_SVG_TAGS: Final[frozenset[str]] = frozenset(
    {
        "svg",
        "g",
        "path",
        "rect",
        "circle",
        "ellipse",
        "line",
        "polyline",
        "polygon",
        "text",
        "tspan",
        "defs",
        "lineargradient",
        "radialgradient",
        "stop",
        "clippath",
        "mask",
        "use",
    }
)

_CSS_RULE_RE = re.compile(r"(?P<selector>[^{}@]+?)\{(?P<body>[^{}]*)\}", re.DOTALL)
_CODE_SELECTOR_RE = re.compile(
    r"\b(code|pre|kbd|samp|hljs|highlight|prism|syntax|shiki|cert|certificate)\b",
    re.IGNORECASE,
)
_MONO_PROP_RE = re.compile(
    r"(?:font-family\s*:\s*[^;]*(?:monospace|--font-mono)|font-variant-numeric\s*:\s*[^;]*tabular-nums)",
    re.IGNORECASE,
)
_TEMPLATE_MONO_CLASS_RE = re.compile(
    r"class\s*=\s*['\"][^'\"]*\b(font-mono|tabular-nums)\b[^'\"]*['\"]",
    re.IGNORECASE,
)
_UPPERCASE_RE = re.compile(r"text-transform\s*:\s*uppercase\b", re.IGNORECASE)
_LETTER_SPACING_EM_RE = re.compile(
    r"letter-spacing\s*:\s*(?P<num>\d*\.?\d+)\s*em\b",
    re.IGNORECASE,
)

_FORM_ACTION_SELECTOR_RE = re.compile(
    r"(action|submit|form|registration|controls|toolbar|cta|footer)",
    re.IGNORECASE,
)
_DASHED_BORDER_RE = re.compile(
    r"border(?:-(?:top|bottom|block-start|block-end))?(?:-style)?\s*:\s*[^;]*\bdashed\b",
    re.IGNORECASE,
)
_FORM_BLOCK_RE = re.compile(r"<form\b[^>]*>.*?</form>", re.DOTALL | re.IGNORECASE)
_HR_TAG_RE = re.compile(r"<hr\b[^>]*>", re.IGNORECASE)

_EXPLICIT_HARDCODED_STAT_RE = re.compile(
    r"\b(?:130,000\+|155,000\+|100,000\+|120,000\+|150,000\+|100k\+|130k\+|155k\+)(?![\w+])",
    re.IGNORECASE,
)
_GENERIC_STAT_NEAR_COMMUNITY_RE = re.compile(r"\b(?:\d{2,3},\d{3}\+|\d{2,3}[kK]\+)(?![\w+])")
_COMMUNITY_CONTEXT_RE = re.compile(
    r"\b(member|learner|practitioner|slack|newsletter|subscriber|student|communit|people|engineer|data)\w*",
    re.IGNORECASE,
)

_COMING_SOON_RE = re.compile(r"\bcoming\s+soon\b", re.IGNORECASE)
_TIMESTAMP_SLOP_RE = re.compile(
    r"every\s+recorded\s+submission\s+has\s+a\s+timestamp\s+later\s+than",
    re.IGNORECASE,
)
_VIEW_ON_GITHUB_RE = re.compile(r"\bview\s+on\s+github\b", re.IGNORECASE)
_SHORT_UI_EMDASH_RE = re.compile(
    r"<(?P<tag>h[1-6]|button|label|figcaption|summary)\b[^>]*>(?P<inner>[^<]{1,140})</(?P=tag)>"
    r"|<(?P<ptag>p|span)\b[^>]*class\s*=\s*['\"][^'\"]*\b(?:hint|caption|subtitle|eyebrow|kicker|meta|description|lead|badge|pill)\b[^'\"]*['\"][^>]*>(?P<pinner>[^<]{1,140})</(?P=ptag)>",
    re.DOTALL | re.IGNORECASE,
)
_EMDASH_RE = re.compile(r"(?:—|&mdash;|&#8212;)")

_CARD_GRID_SELECTOR_RE = re.compile(
    r"(card|grid|tile|deck|stack|list-row|row-list)",
    re.IGNORECASE,
)
_SPACING_PX_RE = re.compile(
    r"\b(?P<prop>(?:row-|column-)?gap|margin(?:-(?:top|right|bottom|left|inline|block)(?:-(?:start|end))?)?|padding(?:-(?:top|right|bottom|left|inline|block)(?:-(?:start|end))?)?)\s*:\s*(?P<val>[^;]+);",
    re.IGNORECASE,
)
_PX_TOKEN_RE = re.compile(r"\b(?P<num>\d+(?:\.\d+)?)px\b", re.IGNORECASE)
_BORDER_RADIUS_RE = re.compile(r"\bborder-radius\s*:\s*(?P<val>[^;]+);", re.IGNORECASE)
_BOX_SHADOW_RE = re.compile(r"\bbox-shadow\s*:\s*(?P<val>[^;]+);", re.IGNORECASE)
_TOKEN_ROOT_SELECTOR_RE = re.compile(r":root|body\.dark-mode|\[data-theme", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Finding:
    category: str
    rule: str
    path: str
    line: int
    message: str
    snippet: str


def _blank_preserving_newlines(match: re.Match[str]) -> str:
    return "\n" * match.group(0).count("\n")


def _strip_template_comments(text: str) -> str:
    text = _DJANGO_BLOCK_COMMENT_RE.sub(_blank_preserving_newlines, text)
    text = _DJANGO_LINE_COMMENT_RE.sub(_blank_preserving_newlines, text)
    text = _HTML_COMMENT_RE.sub(_blank_preserving_newlines, text)
    return text


def _strip_css_comments(text: str) -> str:
    return _CSS_COMMENT_RE.sub(_blank_preserving_newlines, text)


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _snippet_at(lines: list[str], line_no: int) -> str:
    if 1 <= line_no <= len(lines):
        raw = lines[line_no - 1].strip()
        return raw[:140] + ("..." if len(raw) > 140 else "")
    return ""


def _is_skipped_path(rel_posix: str) -> bool:
    return any(fragment in rel_posix for fragment in SKIP_PATH_FRAGMENTS)


def _is_email_template(rel_posix: str) -> bool:
    return any(marker in rel_posix for marker in EMAIL_TEMPLATE_MARKERS)


def _is_pure_custom_property_style(style_val: str) -> bool:
    """Return True if a style attribute only sets CSS custom properties (--foo)."""

    decls = [part.strip() for part in style_val.split(";") if part.strip()]
    if not decls:
        return True
    for decl in decls:
        if ":" not in decl:
            return False
        prop = decl.split(":", 1)[0].strip()
        if not prop.startswith("--"):
            return False
    return True


def _is_tokenized_radius(val: str) -> bool:
    cleaned = val.strip().lower()
    if "var(--radius" in cleaned:
        return True
    allowed_atoms = {"0", "0px", "0rem", "50%", "999px", "9999px", "inherit", "initial", "unset"}
    tokens = [tok for tok in re.split(r"[\s/]+", cleaned) if tok]
    return bool(tokens) and all(tok in allowed_atoms for tok in tokens)


def _is_tokenized_shadow(val: str) -> bool:
    cleaned = val.strip().lower()
    if "var(--shadow" in cleaned:
        return True
    return cleaned in {"none", "inherit", "initial", "unset"}


def _iter_css_blocks(rel_posix: str, raw_text: str) -> list[tuple[str, int]]:
    """Return list of ``(css_text, start_line_offset)`` for a CSS or HTML file."""

    if rel_posix.endswith(".css"):
        return [(_strip_css_comments(raw_text), 0)]
    blocks: list[tuple[str, int]] = []
    for match in _STYLE_BLOCK_RE.finditer(raw_text):
        css_body = _strip_css_comments(match.group(1))
        start_line_offset = raw_text.count("\n", 0, match.start(1))
        blocks.append((css_body, start_line_offset))
    return blocks


def _scan_css_block(
    rel_posix: str,
    css_text: str,
    start_line_offset: int,
    raw_lines: list[str],
    categories: set[str],
    findings: list[Finding],
) -> None:
    is_design_system = rel_posix == "core/static/core/css/design-system.css"
    is_syntax_css = rel_posix.endswith("syntax.css")

    for rule_match in _CSS_RULE_RE.finditer(css_text):
        selector = " ".join(rule_match.group("selector").split())
        body = rule_match.group("body")
        body_start = rule_match.start("body")
        rule_line = start_line_offset + _line_number(css_text, rule_match.start("selector"))

        # 1. Rogue button classes in CSS
        if "buttons" in categories:
            for rogue in _ROGUE_BUTTON_CLASS_RE.finditer(selector):
                findings.append(
                    Finding(
                        category="buttons",
                        rule="rogue-button-variant-css",
                        path=rel_posix,
                        line=rule_line,
                        message=(
                            f"Non-canonical button variant '.{rogue.group(1)}' in CSS; "
                            "use canonical .cta-primary / .cta-secondary / .cta-subtle."
                        ),
                        snippet=_snippet_at(raw_lines, rule_line),
                    )
                )
            # A status/badge/pill/chip is information, never a call to action:
            # flag the primary button fill on a non-interactive selector so a
            # "Passed"/"Next deadline" pill can never read as a button again.
            if _NONINTERACTIVE_PILL_SELECTOR_RE.search(
                selector
            ) and not _INTERACTIVE_SELECTOR_HINT_RE.search(selector):
                for fill_match in _PRIMARY_FILL_RE.finditer(body):
                    line_no = start_line_offset + _line_number(
                        css_text, body_start + fill_match.start()
                    )
                    findings.append(
                        Finding(
                            category="buttons",
                            rule="non-interactive-primary-fill",
                            path=rel_posix,
                            line=line_no,
                            message=(
                                f"Non-interactive '{selector[:60]}' uses the primary "
                                "button fill; use the outline/tinted status-pill tone "
                                "(transparent ground, --green-text edge and text)."
                            ),
                            snippet=_snippet_at(raw_lines, line_no),
                        )
                    )

        # 2. Monospace & fake-mono uppercase labels
        if (
            "monospace_labels" in categories
            and not is_syntax_css
            and not _CODE_SELECTOR_RE.search(selector)
        ):
            if not _TOKEN_ROOT_SELECTOR_RE.search(selector):
                for mono_match in _MONO_PROP_RE.finditer(body):
                    line_no = start_line_offset + _line_number(
                        css_text, body_start + mono_match.start()
                    )
                    findings.append(
                        Finding(
                            category="monospace_labels",
                            rule="monospace-ui-label",
                            path=rel_posix,
                            line=line_no,
                            message=(
                                f"Monospace/tabular-nums UI styling on '{selector[:60]}' "
                                "outside code blocks."
                            ),
                            snippet=_snippet_at(raw_lines, line_no),
                        )
                    )
                if _UPPERCASE_RE.search(body):
                    for ls_match in _LETTER_SPACING_EM_RE.finditer(body):
                        em_val = float(ls_match.group("num"))
                        if em_val >= 0.05:
                            line_no = start_line_offset + _line_number(
                                css_text, body_start + ls_match.start()
                            )
                            findings.append(
                                Finding(
                                    category="monospace_labels",
                                    rule="uppercase-wide-tracking",
                                    path=rel_posix,
                                    line=line_no,
                                    message=(
                                        f"Uppercase + wide letter-spacing ({em_val:g}em) on "
                                        f"'{selector[:60]}' reads as fake-mono UI chrome."
                                    ),
                                    snippet=_snippet_at(raw_lines, line_no),
                                )
                            )

        # 3. Dashed dividers in form/action wrappers
        if "dashed_dividers" in categories and _FORM_ACTION_SELECTOR_RE.search(selector):
            for dash_match in _DASHED_BORDER_RE.finditer(body):
                line_no = start_line_offset + _line_number(
                    css_text, body_start + dash_match.start()
                )
                findings.append(
                    Finding(
                        category="dashed_dividers",
                        rule="dashed-form-divider",
                        path=rel_posix,
                        line=line_no,
                        message=(
                            f"Dashed divider border on form/action selector '{selector[:60]}'; "
                            "remove stray dashed dividers above submit/action rows."
                        ),
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

        # 7. Card/grid spacing & border-radius/box-shadow token consistency
        if "card_spacing_tokens" in categories and not _TOKEN_ROOT_SELECTOR_RE.search(selector):
            if _CARD_GRID_SELECTOR_RE.search(selector):
                for sp_match in _SPACING_PX_RE.finditer(body):
                    val = sp_match.group("val")
                    bad_px = [
                        m.group(0)
                        for m in _PX_TOKEN_RE.finditer(val)
                        if float(m.group("num")) > 2.0
                    ]
                    if bad_px:
                        line_no = start_line_offset + _line_number(
                            css_text, body_start + sp_match.start()
                        )
                        findings.append(
                            Finding(
                                category="card_spacing_tokens",
                                rule="hardcoded-px-card-spacing",
                                path=rel_posix,
                                line=line_no,
                                message=(
                                    f"Hardcoded px spacing ({', '.join(bad_px)}) on "
                                    f"'{sp_match.group('prop')}' in '{selector[:50]}'; "
                                    "use --space-* tokens."
                                ),
                                snippet=_snippet_at(raw_lines, line_no),
                            )
                        )

            if not is_design_system and not is_syntax_css:
                for rad_match in _BORDER_RADIUS_RE.finditer(body):
                    if not _is_tokenized_radius(rad_match.group("val")):
                        line_no = start_line_offset + _line_number(
                            css_text, body_start + rad_match.start()
                        )
                        findings.append(
                            Finding(
                                category="card_spacing_tokens",
                                rule="raw-border-radius",
                                path=rel_posix,
                                line=line_no,
                                message=(
                                    f"Raw border-radius '{rad_match.group('val').strip()}' on "
                                    f"'{selector[:50]}'; use a --radius-* token."
                                ),
                                snippet=_snippet_at(raw_lines, line_no),
                            )
                        )
                for sh_match in _BOX_SHADOW_RE.finditer(body):
                    if not _is_tokenized_shadow(sh_match.group("val")):
                        line_no = start_line_offset + _line_number(
                            css_text, body_start + sh_match.start()
                        )
                        findings.append(
                            Finding(
                                category="card_spacing_tokens",
                                rule="raw-box-shadow",
                                path=rel_posix,
                                line=line_no,
                                message=(
                                    f"Raw box-shadow on '{selector[:50]}'; use a --shadow-* token."
                                ),
                                snippet=_snippet_at(raw_lines, line_no),
                            )
                        )


def _scan_template(
    rel_posix: str,
    raw_text: str,
    categories: set[str],
    findings: list[Finding],
) -> None:
    raw_lines = raw_text.splitlines()
    stripped = _strip_template_comments(raw_text)
    # Strip <style> and <script> bodies when scanning HTML markup/copy
    html_only = _STYLE_BLOCK_RE.sub(_blank_preserving_newlines, stripped)
    html_only = _SCRIPT_BLOCK_RE.sub(_blank_preserving_newlines, html_only)

    # 1. Buttons
    if "buttons" in categories and rel_posix != CANONICAL_BUTTON_TEMPLATE:
        for match in _RAW_CTA_TAG_RE.finditer(html_only):
            line_no = _line_number(html_only, match.start())
            attrs = match.group("attrs")
            findings.append(
                Finding(
                    category="buttons",
                    rule="raw-cta-element",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        f"Raw <{match.group('tag')}> with .cta class; use "
                        "{% button ... %} or {% include 'core/_button.html' ... %}."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )
            if re.search(r"\bstyle\s*=", attrs, re.IGNORECASE):
                findings.append(
                    Finding(
                        category="buttons",
                        rule="inline-button-style",
                        path=rel_posix,
                        line=line_no,
                        message=(
                            "Inline style attribute on a .cta button; "
                            "use canonical button variants."
                        ),
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

        for rogue in _ROGUE_BUTTON_CLASS_RE.finditer(html_only):
            line_no = _line_number(html_only, rogue.start())
            findings.append(
                Finding(
                    category="buttons",
                    rule="rogue-button-variant",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        f"Non-canonical button class '{rogue.group(1)}'; "
                        "use variant='primary' | 'secondary' | 'subtle' | 'text'."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )

        for bare_btn in _BARE_BTN_CLASS_ATTR_RE.finditer(html_only):
            line_no = _line_number(html_only, bare_btn.start())
            findings.append(
                Finding(
                    category="buttons",
                    rule="rogue-button-variant",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        "Non-canonical button class 'btn'; "
                        "use variant='primary' | 'secondary' | 'subtle' | 'text'."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )

        # A submit control that bypasses the canonical include entirely.  Tags
        # already carrying a .cta/btn class are reported above; only the bare
        # ones reach this rule.
        if not any(frag in rel_posix for frag in _SUBMIT_SKIP_FRAGMENTS):
            for submit in _SUBMIT_BUTTON_TAG_RE.finditer(html_only):
                attrs = submit.group("attrs")
                if not _SUBMIT_TYPE_ATTR_RE.search(attrs):
                    continue
                if _COVERED_BUTTON_CLASS_RE.search(attrs):
                    continue
                line_no = _line_number(html_only, submit.start())
                findings.append(
                    Finding(
                        category="buttons",
                        rule="non-include-submit-button",
                        path=rel_posix,
                        line=line_no,
                        message=(
                            "Submit <button> without the canonical include; use "
                            "{% button ... %} or {% include 'core/_button.html' ... %}."
                        ),
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )
            for submit_input in _INPUT_SUBMIT_TAG_RE.finditer(html_only):
                attrs = submit_input.group("attrs")
                if not _INPUT_SUBMIT_TYPE_ATTR_RE.search(attrs):
                    continue
                line_no = _line_number(html_only, submit_input.start())
                findings.append(
                    Finding(
                        category="buttons",
                        rule="non-include-submit-button",
                        path=rel_posix,
                        line=line_no,
                        message=(
                            "Submit <input> without the canonical include; use "
                            "{% button ... %} or {% include 'core/_button.html' ... %}."
                        ),
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

    # 2. Monospace classes in templates
    if "monospace_labels" in categories:
        for mono_cls in _TEMPLATE_MONO_CLASS_RE.finditer(html_only):
            line_no = _line_number(html_only, mono_cls.start())
            findings.append(
                Finding(
                    category="monospace_labels",
                    rule="monospace-template-class",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        f"Utility class '{mono_cls.group(1)}' in template; "
                        "avoid monospace/tabular-nums UI chrome outside code blocks."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )

    # 3. Stray <hr> inside <form>
    if "dashed_dividers" in categories:
        for form_match in _FORM_BLOCK_RE.finditer(html_only):
            form_body = form_match.group(0)
            for hr_match in _HR_TAG_RE.finditer(form_body):
                line_no = _line_number(html_only, form_match.start() + hr_match.start())
                findings.append(
                    Finding(
                        category="dashed_dividers",
                        rule="form-hr-divider",
                        path=rel_posix,
                        line=line_no,
                        message="Stray <hr> divider inside <form>; use spacing tokens instead.",
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

    # 4. Hardcoded community stats
    if "hardcoded_stats" in categories:
        reported_stat_lines: set[int] = set()
        for stat_match in _EXPLICIT_HARDCODED_STAT_RE.finditer(html_only):
            line_no = _line_number(html_only, stat_match.start())
            reported_stat_lines.add(line_no)
            findings.append(
                Finding(
                    category="hardcoded_stats",
                    rule="hardcoded-community-stat",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        f"Hardcoded community stat '{stat_match.group(0)}'; "
                        "use site_stats.* instead."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )
        for stat_match in _GENERIC_STAT_NEAR_COMMUNITY_RE.finditer(html_only):
            line_no = _line_number(html_only, stat_match.start())
            if line_no in reported_stat_lines:
                continue
            window_start = max(0, stat_match.start() - 60)
            window_end = min(len(html_only), stat_match.end() + 60)
            if _COMMUNITY_CONTEXT_RE.search(html_only[window_start:window_end]):
                reported_stat_lines.add(line_no)
                findings.append(
                    Finding(
                        category="hardcoded_stats",
                        rule="hardcoded-community-stat",
                        path=rel_posix,
                        line=line_no,
                        message=(
                            f"Hardcoded community stat '{stat_match.group(0)}'; "
                            "use site_stats.* instead."
                        ),
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

    # 5. Inline style hacks
    if "inline_styles" in categories and not _is_email_template(rel_posix):
        for style_match in _INLINE_STYLE_ATTR_RE.finditer(html_only):
            tag_name = style_match.group("tag").lower()
            if tag_name in _SVG_TAGS:
                continue
            style_val = style_match.group("val")
            if _is_pure_custom_property_style(style_val):
                continue
            line_no = _line_number(html_only, style_match.start())
            findings.append(
                Finding(
                    category="inline_styles",
                    rule="inline-style-attribute",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        f"Inline style override on <{tag_name}>; move styling into "
                        "semantic design-system classes."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )

    # 6. Slop / banned copy tells
    if "slop_copy" in categories:
        for cs_match in _COMING_SOON_RE.finditer(html_only):
            line_no = _line_number(html_only, cs_match.start())
            findings.append(
                Finding(
                    category="slop_copy",
                    rule="coming-soon-copy",
                    path=rel_posix,
                    line=line_no,
                    message="Banned placeholder copy 'Coming Soon' in template.",
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )
        for ts_match in _TIMESTAMP_SLOP_RE.finditer(html_only):
            line_no = _line_number(html_only, ts_match.start())
            findings.append(
                Finding(
                    category="slop_copy",
                    rule="timestamp-slop-copy",
                    path=rel_posix,
                    line=line_no,
                    message=(
                        "Banned boilerplate copy 'Every recorded submission "
                        "has a timestamp later than'."
                    ),
                    snippet=_snippet_at(raw_lines, line_no),
                )
            )
        if rel_posix.startswith("courses/templates/"):
            for gh_match in _VIEW_ON_GITHUB_RE.finditer(html_only):
                line_no = _line_number(html_only, gh_match.start())
                findings.append(
                    Finding(
                        category="slop_copy",
                        rule="view-on-github-course-copy",
                        path=rel_posix,
                        line=line_no,
                        message="Legacy 'View on GitHub' copy in course template.",
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )
        for em_match in _SHORT_UI_EMDASH_RE.finditer(html_only):
            inner = em_match.group("inner") or em_match.group("pinner") or ""
            if _EMDASH_RE.search(inner):
                line_no = _line_number(html_only, em_match.start())
                findings.append(
                    Finding(
                        category="slop_copy",
                        rule="emdash-ui-caption",
                        path=rel_posix,
                        line=line_no,
                        message="Em-dash clutter in short UI heading/caption/label.",
                        snippet=_snippet_at(raw_lines, line_no),
                    )
                )

    # Also scan embedded <style> blocks inside templates
    for css_body, start_line_offset in _iter_css_blocks(rel_posix, stripped):
        _scan_css_block(rel_posix, css_body, start_line_offset, raw_lines, categories, findings)


def iter_target_files(root: Path, path_globs: list[str] | None = None) -> list[Path]:
    """Yield HTML and CSS files under ``root`` matching optional ``path_globs``."""

    matched: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".html", ".css"}:
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        rel_posix = path.relative_to(root).as_posix()
        if _is_skipped_path(rel_posix):
            continue
        if path_globs and not any(
            fnmatch.fnmatch(rel_posix, pattern) or rel_posix == pattern for pattern in path_globs
        ):
            continue
        matched.append(path)
    return matched


def scan_repository(
    root: Path = REPO_ROOT,
    *,
    categories: set[str] | None = None,
    path_globs: list[str] | None = None,
) -> tuple[list[Finding], int]:
    """Scan matching files under ``root`` and return ``(findings, scanned_file_count)``."""

    active_categories = set(CATEGORIES) if not categories else set(categories)
    files = iter_target_files(root, path_globs)
    findings: list[Finding] = []

    for file_path in files:
        rel_posix = file_path.relative_to(root).as_posix()
        raw_text = file_path.read_text(encoding="utf-8", errors="replace")
        if file_path.suffix.lower() == ".css":
            raw_lines = raw_text.splitlines()
            for css_body, start_offset in _iter_css_blocks(rel_posix, raw_text):
                _scan_css_block(
                    rel_posix,
                    css_body,
                    start_offset,
                    raw_lines,
                    active_categories,
                    findings,
                )
        else:
            _scan_template(rel_posix, raw_text, active_categories, findings)

    findings.sort(key=lambda item: (item.category, item.path, item.line, item.rule))
    return findings, len(files)


def build_summary(findings: list[Finding], scanned_files: int) -> dict[str, object]:
    """Aggregate finding counts by category, rule, and top offending files."""

    by_category = Counter(f.category for f in findings)
    by_rule = Counter(f.rule for f in findings)
    by_file = Counter(f.path for f in findings)
    return {
        "scanned_files": scanned_files,
        "total_findings": len(findings),
        "by_category": {cat: by_category.get(cat, 0) for cat in CATEGORIES},
        "by_rule": dict(by_rule.most_common()),
        "top_files": [{"path": p, "count": c} for p, c in by_file.most_common(15)],
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="On-demand static analyzer for DataTalksClub UI de-slop checks."
    )
    parser.add_argument(
        "--category",
        action="append",
        default=[],
        help=(
            "Limit to one or more categories (repeatable or comma-separated). "
            f"Choices: {', '.join(CATEGORIES)}"
        ),
    )
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        help="Glob or relative path filter (repeatable, e.g. 'templates/core/*.html').",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory to scan (default: repo root).",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print category counts and top offending files instead of every finding.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="Exit with status 1 if any findings are reported.",
    )
    return parser.parse_args(argv)


def _resolve_categories(raw_values: list[str]) -> set[str]:
    if not raw_values:
        return set(CATEGORIES)
    selected: set[str] = set()
    for raw in raw_values:
        for item in raw.split(","):
            name = item.strip()
            if not name:
                continue
            if name not in CATEGORIES:
                raise SystemExit(
                    f"Unknown category {name!r}. Valid categories: {', '.join(CATEGORIES)}"
                )
            selected.add(name)
    return selected


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    selected_categories = _resolve_categories(args.category)
    findings, scanned_files = scan_repository(
        args.root.resolve(),
        categories=selected_categories,
        path_globs=args.path or None,
    )
    summary = build_summary(findings, scanned_files)

    if args.as_json:
        payload: dict[str, object] = {"summary": summary}
        if not args.summary:
            payload["findings"] = [asdict(f) for f in findings]
        print(json.dumps(payload, indent=2))
    elif args.summary:
        print(f"UI De-Slop Summary ({scanned_files} files scanned, {len(findings)} findings)")
        print("\nBy category:")
        by_cat = summary["by_category"]
        assert isinstance(by_cat, dict)
        for cat in CATEGORIES:
            if cat in selected_categories:
                print(f"  {cat:<22} {by_cat.get(cat, 0)}")
        top_files = summary["top_files"]
        assert isinstance(top_files, list)
        if top_files:
            print("\nTop files:")
            for entry in top_files:
                print(f"  {entry['count']:>4}  {entry['path']}")
    else:
        for finding in findings:
            print(
                f"[{finding.category}:{finding.rule}] {finding.path}:{finding.line}: "
                f"{finding.message}"
            )
            if finding.snippet:
                print(f"    {finding.snippet}")
        print(f"\nTotal: {len(findings)} finding(s) across {scanned_files} scanned file(s).")

    if args.fail_on_findings and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
