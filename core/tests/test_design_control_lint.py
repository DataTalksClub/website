"""The control and token boundary, as checks instead of a memory.

The border tokens (``core/tests/test_design_border_tokens.py``) pin the value
of every edge in page and partial CSS to the token system, and the CSS
guardrails (``core/tests/test_css_guardrails.py``) ratchet legacy debt down.
Four reintroduction vectors are guarded, unconditionally:

* a retired hard offset shadow -- the ``--shadow-cta*`` family is retired
  under any name: not defined (any suffix), not referenced via ``var(...)``,
  and not drawn as a raised zero-blur offset.  The check has no arming gate,
  no skip and no allowlist; a regression fixture re-adds the exact removed
  declaration to the canonical partial and proves the real test fails instead
  of skipping;
* a shadow alias -- a ``--shadow-*``-style token defined outside the canonical
  partial, so the vocabulary forks silently;
* page CSS drawn into a template's ``style="..."`` attribute, where no token
  audit can reach it;
* a button drawn locally -- a ``*-btn``/``*-button`` class defined outside the
  shared sheets instead of the canonical ``.cta`` control
  (``_docs/design/design-system.md`` "Buttons and links").

This test closes them, on top of the same scanners the rest of the system
uses: ``test_support/css_audit.py`` for parsing and
``scripts/ui_deslop_check.py`` for the markup-level deslop rules.  Legacy debt
keeps one-sided ratchets (a count may only go down, and a new file never gets
an entry for free) -- but only for the soft raw shadows and forked aliases the
two seeded legacy sheets already carry; the retirement itself has no
allowance.  Art is not a false positive: drawn illustration shadows derive
their offsets from ``--art-u`` in ``event-art.css`` and are part of the
drawing system, popovers float on the ``--shadow-popover`` token, focus stays
on ``outline``/zero-offset rings, and the academy band's full-bleed ``0 0 0
100vmax`` spread is a ring, not a raised control.
"""

from __future__ import annotations

import re
import unittest
from collections import defaultdict
from functools import cache
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from scripts import ui_deslop_check
from test_support import css_audit

ROOT = Path(__file__).resolve().parents[2]

CANONICAL_PARTIAL = "core/static/core/css/design-system.css"

#: The Django admin skin lives outside the design system, and HTML email
#: cannot use CSS custom properties at all (the same exclusions the border
#: token test applies).
EXCLUDED_PREFIXES = ("templates/unfold/",)
EXCLUDED_FILES = frozenset(
    {
        "templates/community_base/mail/email.html",
        "core/templates/accessibility/email.html",
    }
)

#: Shadow properties the token vocabulary controls.
SHADOW_PROPERTIES = frozenset({"box-shadow", "text-shadow"})

#: Values that switch a shadow off (or delegate it wholesale).
SHADOW_OFF_SWITCH = frozenset({"none", "inherit", "initial", "unset"})

#: ``var(--shadow-...)`` references must resolve to a token defined on the
#: canonical partial's ``:root`` / ``body.dark-mode`` token blocks.
SHADOW_TOKEN_REFERENCE = re.compile(r"^var\((--shadow-[a-z0-9-]+)\)$")

#: The retired control-shadow family (owner 2026-12-16): defined as
#: ``--shadow-cta`` plus any suffix, referenced as ``var(--shadow-cta...)``.
#: The retirement is unconditional -- no arming gate, no skip, no allowlist:
#: it fails while the tokens are still defined (the paired removal commits
#: ship with this test) and a reintroduction under any name fails again, even
#: in the canonical partial itself.  A regression fixture below does exactly
#: that and proves the real test fails instead of skipping.
RETIRED_SHADOW_TOKEN = re.compile(r"^--shadow-cta(?:-[a-z0-9-]+)?$")
RETIRED_SHADOW_REFERENCE = re.compile(r"var\(--shadow-cta(?:-[a-z0-9-]+)?\s*[,)]")

#: Custom property namespaces that belong to the border and shadow system:
#: defining one outside the canonical partial forks the vocabulary.
DESIGN_SYSTEM_NAMESPACES = re.compile(r"^--(shadow|border|radius|outline|rule|seam)")

#: Button-labelled classes: the canonical control is the partial's ``.cta``
#: family; any other ``*-btn``/``*-button`` class a page rule styles is a
#: local fork (classes the partial itself defines -- ``.cb-button``,
#: ``.scroller-button`` -- are canonical controls, not forks).
BUTTON_CLASS = re.compile(r"\.([a-z0-9][a-z0-9-]*(?:btn|button))(?![\w-])")

#: Raw soft shadow usages still in the two legacy sheets (soft blurs and
#: inset hairlines that predate the token vocabulary).  One-sided ratchet:
#: the count per file may only go down, a new file never gets an entry for
#: free -- and a hard offset never rides under this ceiling at all: it fails
#: outright in the retirement check.
LEGACY_SHADOW_RATCHET: dict[str, int] = {
    "content/faq_assets/css/main.css": 3,
    "courses/static/courses.css": 6,
}
LEGACY_ALIAS_RATCHET: dict[str, int] = {
    "content/faq_assets/css/main.css": 8,
    "courses/static/courses.css": 4,
}
LEGACY_FORK_RATCHET: dict[str, int] = {
    "courses/static/courses.css": 38,
    "courses/templates/courses/dashboard.html": 2,
}

#: Inline ``style="..."`` attributes still in templates, counted by the
#: ``inline_styles`` deslop rule (SVG primitives, pure custom-property
#: bindings and email templates are exempt by construction).  One-sided:
#: a count may only go down, new files start at zero.
INLINE_STYLE_RATCHET: dict[str, int] = {
    "courses/templates/courses/_cohort_setup.html": 1,
    "courses/templates/courses/course.html": 1,
    "courses/templates/courses/dashboard.html": 14,
    "courses/templates/courses/referrals.html": 1,
    "courses/templates/homework/stats.html": 1,
    "courses/templates/projects/stats.html": 3,
    "studio_courses/templates/studio_courses/project_submissions.html": 1,
    "surveys/templates/surveys/thanks.html": 1,
    "templates/core/_member_home_your_courses.html": 1,
    "templates/core/_progress_bar.html": 1,
    "templates/public/_event_registration_rule.html": 2,
    "templates/studio/audit_detail.html": 1,
    "templates/studio/audit_list.html": 1,
    "templates/studio/course_launch.html": 2,
    "templates/studio/event_identities.html": 1,
    "templates/studio/launch_announcement.html": 2,
    "templates/studio/launch_templates.html": 1,
    "templates/studio/sponsor_detail.html": 1,
    "templates/unfold/layouts/unauthenticated.html": 1,
}

#: Raw ``<button type="submit">``-style controls that bypass the canonical
#: button include (the deslop ``buttons`` rules).
RAW_BUTTON_RATCHET: dict[str, int] = {
    "event_livestream/templates/event_livestream/host_stream.html": 1,
}

_LENGTH = re.compile(r"^-?(?:\d+(?:\.\d+)?|\.\d+)(?:px|rem|em|vh|vw|vmin|vmax|ch|%)?$")
_ART_PATTERN = re.compile(r"var\(--art-u\)")


def _split_top_level(value: str, separator: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current = ""
    for char in value:
        depth += char == "("
        depth -= char == ")"
        if char == separator and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    if current.strip():
        parts.append(current.strip())
    return parts


def _atoms(segment: str) -> list[str]:
    return _split_top_level(segment, " ")


def _numeric(token: str) -> float | None:
    digits = re.sub(r"[a-z%]+", "", token.lower())
    try:
        return float(digits)
    except ValueError:
        return None


def _lengths(segment: str) -> list[str]:
    """The leading length atoms of one shadow, after a leading ``inset``."""

    atoms = _atoms(segment)
    lengths: list[str] = []
    for atom in atoms:
        low = atom.lower()
        if low == "inset" and not lengths:
            continue
        if _LENGTH.match(low):
            lengths.append(low)
        else:
            break
    return lengths


def _zero_pair(lengths: list[str]) -> bool:
    return len(lengths) >= 2 and all(_numeric(token) == 0.0 for token in lengths[:2])


def _provably_soft_or_none(segment: str) -> bool:
    """True when a shadow definition segment is provably safe.

    Safe means: an off switch, drawn art, a zero-offset ring, a soft shadow
    (a blur length strictly above zero), a bare ``var()`` token reference, or
    a length-free value (a colour or colour alias in the ``--shadow``
    namespace).  Unprovable shapes -- offsets the audit cannot resolve --
    would let the retired style back in unreviewed.
    """

    low = segment.lower()
    if low in SHADOW_OFF_SWITCH or _ART_PATTERN.search(low):
        return True
    if SHADOW_TOKEN_REFERENCE.match(low):
        return True
    lengths = _lengths(segment)
    if not lengths:
        # Length-free means one atom: a colour or a bare token reference.  A
        # longer value is a shadow shape whose offsets the audit cannot
        # resolve, so it must not pass.
        return len(_atoms(segment)) <= 1
    if _zero_pair(lengths):
        return True
    if len(lengths) >= 3:
        blur = _numeric(lengths[2])
        return blur is not None and blur > 0
    return False


def _hard_offset_shadow(segment: str) -> bool:
    """True for the retired raised style in a shadow *usage*: non-zero
    offsets and no blur (an explicit ``0`` or a missing blur length).

    Not hard: an ``inset`` value (an inner hairline, not a raised control), a
    zero-offset value (a ring), a bare ``var()`` token reference (judged at
    its definition), a drawn ``--art-u`` shadow, and any soft blur -- soft
    raw usages stay legacy debt under the ratchet instead.
    """

    low = segment.lower()
    if low in SHADOW_OFF_SWITCH or low.startswith("inset"):
        return False
    if _ART_PATTERN.search(low) or SHADOW_TOKEN_REFERENCE.match(low):
        return False
    lengths = _lengths(low)
    if len(lengths) < 2 or _zero_pair(lengths):
        return False
    blur = _numeric(lengths[2]) if len(lengths) >= 3 else 0.0
    return blur == 0.0


def retired_definition_failures(definitions: list[tuple[str, str]]) -> list[str]:
    """Violations of the retirement, always.

    No ``--shadow-cta*`` token may be defined again under any suffix, and no
    other ``--shadow-*`` definition anywhere may draw a shape that is not a
    provably soft shadow, a ring, drawn art, a token/colour alias, or
    ``none``.
    """

    failures = []
    for name, value in definitions:
        if RETIRED_SHADOW_TOKEN.match(name):
            failures.append(f"{name} is retired and may not be re-defined: {value}")
            continue
        for segment in _split_top_level(value, ","):
            if not segment:
                continue
            if not _provably_soft_or_none(segment):
                failures.append(
                    f"{name}: {segment} is not a provably soft shadow, a ring, drawn art, or none"
                )
    return failures


def classify_shadow_value(value: str, live_tokens: frozenset[str]) -> list[tuple[str, str]]:
    """Off-system parts of one shadow value, as ``(kind, segment)`` pairs.

    ``raw-shadow-hard`` is the retired raised style and fails outright; every
    other off-system segment is legacy debt for the per-file ratchet.
    """

    problems: list[tuple[str, str]] = []
    for segment in _split_top_level(value, ","):
        if not segment:
            continue
        if _ART_PATTERN.search(segment):
            continue
        low = segment.lower()
        if low in SHADOW_OFF_SWITCH:
            continue
        reference = SHADOW_TOKEN_REFERENCE.match(low)
        if reference:
            if reference[1] not in live_tokens:
                problems.append(("shadow-token-reference", segment))
            continue
        if _zero_pair(_lengths(segment)):
            continue
        if _hard_offset_shadow(segment):
            problems.append(("raw-shadow-hard", segment))
            continue
        problems.append(("raw-shadow", segment))
    return problems


def _live_shadow_tokens() -> frozenset[str]:
    partial = css_audit.stylesheet_text(CANONICAL_PARTIAL)
    names = set()
    for rule in css_audit.rules(partial):
        for name, _ in css_audit.declarations(rule.body):
            if name.startswith("--shadow"):
                names.add(name)
    return frozenset(names)


def _partial_defined_classes() -> frozenset[str]:
    partial = css_audit.stylesheet_text(CANONICAL_PARTIAL)
    names: set[str] = set()
    for rule in css_audit.rules(partial):
        names.update(re.findall(r"\.([a-z][\w-]*)", rule.selector))
    return frozenset(names)


@cache
def _scanned_sources() -> list[str]:
    sources = []
    for path in css_audit.all_css_sources():
        if path.startswith(EXCLUDED_PREFIXES) or path in EXCLUDED_FILES:
            continue
        sources.append(path)
    return sources


@cache
def _shadow_findings() -> tuple[dict[str, list[str]], list[str]]:
    """Raw shadow usages, in two parts: the per-file legacy debt the ratchet
    governs, and the retired hard-offset usages, which are kept out of the
    ratchet so no ceiling can hide them."""

    live = _live_shadow_tokens()
    debt: dict[str, list[str]] = {}
    hard: list[str] = []
    for path in _scanned_sources():
        pairs: list[tuple[str, str]] = []
        text = css_audit.all_stylesheet_text(path)
        for rule in css_audit.rules(text):
            for name, value in css_audit.declarations(rule.body):
                if name not in SHADOW_PROPERTIES:
                    continue
                for kind, segment in classify_shadow_value(value, live):
                    pairs.append((kind, f"{rule.selector} {{ {name}: {segment} }}"))
        if not path.endswith(".css"):
            for attribute in css_audit.inline_style_attributes(path):
                for name, value in css_audit.declarations(attribute):
                    if name in SHADOW_PROPERTIES:
                        for kind, segment in classify_shadow_value(value, live):
                            pairs.append((kind, f'style="{name}: {segment}"'))
        for kind, finding in pairs:
            if kind == "raw-shadow-hard":
                hard.append(f"{path}: {finding} [{kind}]")
            else:
                debt.setdefault(path, []).append(f"{finding} [{kind}]")
    return debt, hard


@cache
def _retired_reference_findings() -> list[str]:
    """``var(--shadow-cta...)`` references anywhere, in any declaration.

    Searched at the text level on purpose: a reintroduction into the partial
    would make the token "live" again and slip past the live-token reference
    check in :func:`classify_shadow_value`.
    """

    return [
        f"{path}: reference to the retired {hit}"
        for path in _scanned_sources()
        for hit in RETIRED_SHADOW_REFERENCE.findall(css_audit.all_stylesheet_text(path))
    ]


@cache
def _alias_findings() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in _scanned_sources():
        if path == CANONICAL_PARTIAL:
            continue
        findings = []
        text = css_audit.all_stylesheet_text(path)
        for rule in css_audit.rules(text):
            for name, value in css_audit.declarations(rule.body):
                if name.startswith("--") and DESIGN_SYSTEM_NAMESPACES.match(name):
                    findings.append(f"{rule.selector} {{ {name}: {value} }}")
        if not path.endswith(".css"):
            for attribute in css_audit.inline_style_attributes(path):
                for name, _ in css_audit.declarations(attribute):
                    if name.startswith("--") and DESIGN_SYSTEM_NAMESPACES.match(name):
                        findings.append(f'style="{name}"')
        if findings:
            found[path] = findings
    return found


@cache
def _shadow_token_definitions() -> list[tuple[str, str]]:
    definitions: list[tuple[str, str]] = []
    for path in _scanned_sources():
        text = css_audit.all_stylesheet_text(path)
        for rule in css_audit.rules(text):
            for name, value in css_audit.declarations(rule.body):
                if name.startswith("--shadow"):
                    definitions.append((name, value))
    return definitions


@cache
def _fork_findings() -> dict[str, list[str]]:
    canonical = _partial_defined_classes()
    found: dict[str, list[str]] = {}
    for path in _scanned_sources():
        if path.startswith(css_audit.SHARED_SHEETS):
            continue
        findings = []
        for rule in css_audit.rules(css_audit.stylesheet_text(path)):
            for name in BUTTON_CLASS.findall(rule.selector):
                if name not in canonical:
                    findings.append(f"{rule.selector} :: .{name}")
        if findings:
            found[path] = findings
    return found


@cache
def _deslop_findings() -> dict[tuple[str, str], list[str]]:
    findings, _ = ui_deslop_check.scan_repository(ROOT, categories={"inline_styles", "buttons"})
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for finding in findings:
        grouped[(finding.path, finding.rule)].append(finding.snippet)
    return grouped


def _clear_scanner_caches() -> None:
    """Reset every cached scan, so a fixture that swaps the stylesheet text
    underneath the scanners is seen exactly (and only) while it is active."""

    for cached in (
        _scanned_sources,
        _shadow_findings,
        _alias_findings,
        _retired_reference_findings,
        _shadow_token_definitions,
        _fork_findings,
        _deslop_findings,
    ):
        cached.cache_clear()


def _ratchet(found: dict[str, list[str]], allowed: dict[str, int]) -> list[str]:
    """One-sided ratchet: a count may only go down; new files start at zero."""

    failures = []
    for path, findings in sorted(found.items()):
        ceiling = allowed.get(path, 0)
        if len(findings) > ceiling:
            failures.append(f"{path}: {len(findings)} of {ceiling} allowed: {findings[:3]}")
    return failures


def _report(failures: list[str], what: str) -> str:
    return f"{what}:\n" + "\n".join(failures)


class ControlLintTests(SimpleTestCase):
    maxDiff = None

    def test_shadows_come_from_the_token_vocabulary(self) -> None:
        """Every shadow usage is ``none``, a live ``--shadow-*`` token, a
        zero-offset ring or drawn art.  The soft raw leftovers in the seeded
        legacy sheets are the only exception, and only as a ratchet."""

        debt, _hard = _shadow_findings()
        self.assertEqual(
            _ratchet(debt, LEGACY_SHADOW_RATCHET),
            [],
            _report(
                _ratchet(debt, LEGACY_SHADOW_RATCHET),
                "raw or dead shadow found; use a --shadow-* token, none, a "
                "zero-offset focus ring, or the --art-u drawing pattern "
                "(see _docs/design/design-system.md)",
            ),
        )

    def test_design_system_namespaces_are_defined_only_in_the_partial(self) -> None:
        """``--shadow-*``-style tokens have one definition site; a page or
        feature sheet that defines its own forks the vocabulary."""

        failures = _ratchet(_alias_findings(), LEGACY_ALIAS_RATCHET)
        self.assertEqual(failures, [], _report(failures, "shadow/border token alias defined"))

    def test_retired_hard_offset_shadows_stay_retired(self) -> None:
        """The ``--shadow-cta*`` retirement is unconditional: no arming gate,
        no skip, no allowlist.  The retired family may not be defined under
        any suffix, referenced via ``var(...)``, or drawn as a raised
        zero-blur offset anywhere -- and no other ``--shadow*`` token may be
        defined with an unprovable (typically hard) shape."""

        debt, hard = _shadow_findings()
        failures = [
            *retired_definition_failures(_shadow_token_definitions()),
            *_retired_reference_findings(),
            *hard,
        ]
        self.assertEqual(
            failures,
            [],
            _report(
                failures,
                "retired hard offset shadow found; controls carry no shadow "
                "(none, --shadow-popover, a zero-offset ring, or the --art-u "
                "drawing pattern)",
            ),
        )

    def test_reintroducing_the_retired_declaration_fails_the_real_test(self) -> None:
        """The guard must not disarm itself.  Putting the exact declaration
        the retirement removed back into the canonical partial makes the real
        retirement test FAIL -- the guard this file replaces skipped in
        exactly that case, which is the hole it exists to close."""

        reintroduced = ":root { --shadow-cta: 0.3rem 0.3rem 0 var(--shadow); }"
        original = css_audit.all_stylesheet_text

        def partial_with_reintroduction(path: str) -> str:
            text = original(path)
            if path == CANONICAL_PARTIAL:
                text = f"{text}\n{reintroduced}"
            return text

        with mock.patch.object(css_audit, "all_stylesheet_text", partial_with_reintroduction):
            _clear_scanner_caches()
            try:
                result = unittest.TestResult()
                ControlLintTests("test_retired_hard_offset_shadows_stay_retired").run(result)
            finally:
                _clear_scanner_caches()

        self.assertEqual(result.skipped, [], "the retirement check must never skip")
        self.assertEqual(result.errors, [], "the retirement check must fail, not error")
        self.assertEqual(
            len(result.failures),
            1,
            f"the reintroduced declaration must fail the real test: {result.failures}",
        )
        self.assertIn("--shadow-cta is retired", result.failures[0][1])

    def test_templates_do_not_carry_inline_css(self) -> None:
        found = {
            path: findings
            for (path, rule), findings in _deslop_findings().items()
            if rule == "inline-style-attribute"
        }
        failures = _ratchet(found, INLINE_STYLE_RATCHET)
        self.assertEqual(
            failures,
            [],
            _report(
                failures,
                "inline style attribute found; move the styling into a sheet "
                "rule (or a custom-property binding for data-driven values)",
            ),
        )

    def test_buttons_go_through_the_canonical_control(self) -> None:
        # The deslop buttons category carries several rules; keep the ratchet
        # per path across all of them so a second kind of bypass fails too.
        per_path: dict[str, list[str]] = defaultdict(list)
        for (path, rule), snippets in _deslop_findings().items():
            if rule.startswith(("raw-cta", "rogue-button", "inline-button-style", "non-include")):
                per_path[path].extend(snippets)
        failures = _ratchet(dict(per_path), RAW_BUTTON_RATCHET)
        self.assertEqual(
            failures,
            [],
            _report(failures, "raw button control found; use {% button %} / core/_button.html"),
        )

    def test_button_classes_live_in_the_canonical_sheet(self) -> None:
        """A ``*-btn``/``*-button`` class is a control; controls are defined
        once, in the shared sheets, never restyled into being by a page."""

        failures = _ratchet(_fork_findings(), LEGACY_FORK_RATCHET)
        self.assertEqual(failures, [], _report(failures, "local button class defined"))

    def test_the_scanners_catch_what_they_promise(self) -> None:
        """Failing and passing fixtures for every detector above."""

        live = frozenset({"--shadow-popover"})
        with self.subTest("shadow detectors"):
            self.assertEqual(classify_shadow_value("none", live), [])
            self.assertEqual(classify_shadow_value("var(--shadow-popover)", live), [])
            self.assertEqual(classify_shadow_value("0 0 0 3px var(--focus-ring)", live), [])
            self.assertEqual(classify_shadow_value("0 0 0 100vmax var(--band-fill)", live), [])
            self.assertEqual(
                classify_shadow_value("var(--shadow-popover), 0 0 0 1px var(--line-soft)", live),
                [],
            )
            self.assertEqual(
                classify_shadow_value("calc(var(--art-u) * 8) calc(var(--art-u) * 8) 0 red", live),
                [],
            )
            self.assertEqual(
                classify_shadow_value("0.3rem 0.3rem 0 var(--shadow)", live),
                [("raw-shadow-hard", "0.3rem 0.3rem 0 var(--shadow)")],
            )
            self.assertEqual(
                classify_shadow_value("2px 2px var(--ink)", live),
                [("raw-shadow-hard", "2px 2px var(--ink)")],
            )
            self.assertEqual(
                classify_shadow_value("0 4px 8px rgba(0, 0, 0, 0.2)", live),
                [("raw-shadow", "0 4px 8px rgba(0, 0, 0, 0.2)")],
            )
            self.assertEqual(
                classify_shadow_value("var(--shadow-cta)", live),
                [("shadow-token-reference", "var(--shadow-cta)")],
            )
            self.assertEqual(
                classify_shadow_value("inset 0 1px 0 rgba(0, 0, 0, 0.2)", live),
                [("raw-shadow", "inset 0 1px 0 rgba(0, 0, 0, 0.2)")],
            )
        with self.subTest("retired family boundaries"):
            for name in (
                "--shadow-cta",
                "--shadow-cta-sm",
                "--shadow-cta-pill",
                "--shadow-cta-bubble",
                "--shadow-cta-hover",
            ):
                self.assertTrue(RETIRED_SHADOW_TOKEN.match(name), name)
            for name in ("--shadow-cta2", "--shadow-ctar", "--shadow-popover", "--shadow-soft"):
                self.assertIsNone(RETIRED_SHADOW_TOKEN.match(name), name)
            for value in (
                "var(--shadow-cta)",
                "var(--shadow-cta-sm)",
                "var(--shadow-cta-bubble)",
                "box-shadow: var(--shadow-cta-hover)",
                "var(--shadow-cta, red)",
            ):
                self.assertIsNotNone(RETIRED_SHADOW_REFERENCE.search(value), value)
            for value in ("var(--shadow-cta2)", "var(--shadow)", "var(--shadow-popover)"):
                self.assertIsNone(RETIRED_SHADOW_REFERENCE.search(value), value)
        with self.subTest("retirement definitions"):
            self.assertEqual(
                retired_definition_failures(
                    [
                        ("--shadow-popover", "0 0.75rem 1.75rem var(--shadow-soft)"),
                        ("--shadow", "rgba(30, 33, 54, 0.9)"),
                        ("--shadow-soft", "rgba(30, 33, 54, 0.16)"),
                    ]
                ),
                [],
                "the soft popover token and the shadow colour tokens stay legal",
            )
            self.assertEqual(
                retired_definition_failures([("--shadow-cta", "0.3rem 0.3rem 0 var(--shadow)")]),
                [
                    "--shadow-cta is retired and may not be re-defined: "
                    "0.3rem 0.3rem 0 var(--shadow)"
                ],
            )
            self.assertEqual(
                retired_definition_failures(
                    [("--shadow-cta-hover", "0.2rem 0.2rem 0 var(--shadow)")]
                ),
                [
                    "--shadow-cta-hover is retired and may not be re-defined: "
                    "0.2rem 0.2rem 0 var(--shadow)"
                ],
            )
            self.assertNotEqual(
                retired_definition_failures([("--shadow-card", "2px 2px 0 var(--ink)")]),
                [],
                "a new hard offset token under a new name fails too",
            )
            self.assertNotEqual(
                retired_definition_failures(
                    [("--shadow-card", "var(--space-2) var(--space-2) 0 var(--ink)")]
                ),
                [],
                "an unresolvable offset shape fails; it must be provably soft",
            )
        with self.subTest("hard offset usage fixtures"):
            self.assertTrue(_hard_offset_shadow("0.3rem 0.3rem 0 var(--shadow)"))
            self.assertTrue(_hard_offset_shadow("0 3px 0 var(--ink)"))
            self.assertTrue(_hard_offset_shadow("2px 2px var(--ink)"))
            self.assertFalse(_hard_offset_shadow("0 0 0 3px var(--focus-ring)"))
            self.assertFalse(_hard_offset_shadow("0 0 0 100vmax var(--band-fill)"))
            self.assertFalse(_hard_offset_shadow("0 4px 12px var(--shadow-hover)"))
            self.assertFalse(_hard_offset_shadow("inset 0 1px 0 rgba(208, 215, 222, 0.2)"))
            self.assertFalse(_hard_offset_shadow("var(--shadow-popover)"))
            self.assertFalse(
                _hard_offset_shadow("calc(var(--art-u) * 8) calc(var(--art-u) * 8) 0 red")
            )
        with self.subTest("one rule, one definition site"):
            # A shadow alias defined outside the partial is caught wherever it
            # appears, including inside a template <style> block.
            css = ".hero { --shadow-card: 2px 2px 0 red; box-shadow: var(--shadow-card); }"
            aliases = [
                name
                for rule in css_audit.rules(css)
                for name, _ in css_audit.declarations(rule.body)
                if name.startswith("--") and DESIGN_SYSTEM_NAMESPACES.match(name)
            ]
            self.assertEqual(aliases, ["--shadow-card"])
        with self.subTest("button forks"):
            self.assertTrue(BUTTON_CLASS.search(".hero-button"))
            self.assertTrue(BUTTON_CLASS.search(".pay-btn"))
            self.assertIsNone(BUTTON_CLASS.search(".button-row"))
            self.assertIsNone(BUTTON_CLASS.search(".copy-button-target-label"))
            self.assertIsNone(BUTTON_CLASS.search(".cta"))
        with self.subTest("inline attribute parsing"):
            attribute = "--row-cols: minmax(0, 1fr) auto"
            self.assertEqual(
                css_audit.declarations(attribute), [("--row-cols", "minmax(0, 1fr) auto")]
            )
            self.assertFalse(DESIGN_SYSTEM_NAMESPACES.match("--row-cols"))
