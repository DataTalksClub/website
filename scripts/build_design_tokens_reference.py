#!/usr/bin/env python3
"""Build ``_docs/design/tokens.md``, the one lookup for every design token.

The reference is generated from the canonical token blocks of
``core/static/core/css/design-system.css`` (``:root``, ``body.dark-mode`` and
the composite ``:root, body`` block): every token, grouped by family, with its
light value, its dark value, a one-line purpose and how often the shipped
stylesheets and templates use it.  Nothing in it is typed by hand, so it cannot
drift from the CSS the way a hand-kept table does.

A token's purpose is the comment that trails its declaration::

    --text-sm: 0.85rem; /* fineprint, hints, sublines, banner text */

Tokens declared before that convention take theirs from ``PURPOSES`` below
(which wins when both exist).  A token with neither fails the build: add the
trailing comment.

Run it after adding, renaming or changing a token::

    uv run python scripts/build_design_tokens_reference.py          # rewrite
    uv run python scripts/build_design_tokens_reference.py --check  # fail if stale

``core/tests/test_design_token_library.py`` runs the same check.  It ignores the
"Uses" column, which moves with every stylesheet edit and is refreshed whenever
the file is rebuilt.  No Django boot is needed.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN_SHEET = "core/static/core/css/design-system.css"
REFERENCE = "_docs/design/tokens.md"

#: Where a ``var(--token)`` use is counted: shipped sheets, templates and scripts.
_USE_PATTERNS = ("*.css", "*.html", "*.js")
_EXCLUDED = (
    "vendor/",
    "/admin/",
    "_docs/",
    "playwright_tests/",
    "test_support/",
    "e2e/",
    "/tests/",
    "staticfiles/",
)

_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_USES_CELL = re.compile(r"\| \d+ \|$", re.M)

#: The breakpoint tiers.  ``@media`` cannot read a custom property, so these are
#: constants written as literals: (name, value, the pair as written, what changes).
BREAKPOINTS = (
    ("phone / tablet", "36rem", "`max-width: 35.99rem` / `min-width: 36rem`", "the tablet tier"),
    ("shell gutter", "40rem", "`max-width: 39.99rem` / `min-width: 40rem`", "shell padding grows"),
    ("reshape", "48rem", "`max-width: 47.99rem` / `min-width: 48rem`", "the narrow layout ends"),
    ("desktop", "62rem", "`max-width: 61.99rem` / `min-width: 62rem`", "the wide grids open"),
    ("full navigation", "69rem", "`max-width: 68.99rem` / `min-width: 69rem`", "the nav link row"),
)

#: Purposes of the tokens declared without a trailing comment, from the guide's
#: token tables and the block comments in the sheet.
PURPOSES: dict[str, str] = {
    "--cream": "page and band background, the paper ground",
    "--lavender": "content band, tinted panels",
    "--mint": "events band, build panels",
    "--card": "card and control surfaces",
    "--ink": "headings, strong text, the dark band",
    "--body-text": "body copy",
    "--muted": "secondary copy, metadata",
    "--line": "the ink edge of `--border-strong` (buttons, drawn marks)",
    "--line-soft": "soft frames, rules and seams",
    "--green": "primary action fill, hub accents",
    "--green-bright": "live markers, progress fill",
    "--green-deep": "quiet green notes",
    "--indigo": "links, time marks",
    "--indigo-soft": "soft indigo fills, avatars",
    "--shadow-soft": "the colour of the popover blur (`--shadow-popover`)",
    "--focus": "the focus outline's colour",
    "--on-green": "text on a green fill",
    "--band-ink-bg": "the ground of the ink closing band",
    "--on-ink": "heading text on the ink closing band",
    "--on-ink-muted": "the quieter subline on the ink closing band",
    "--backdrop": "the dim behind a modal dialog",
    "--page-dark": "the dark theme's page ground, named so the root can paint it before boot",
    "--green-text": "green in its text role",
    "--page": "the body background",
    "--chart-ground": "the plate behind a chart image drawn in dark ink; light in both themes",
    "--chart-bar": "the bar of an article's survey chart",
    "--chart-tone-1": "pie chart answer 1 (brand indigo)",
    "--chart-tone-2": "pie chart answer 2 (green)",
    "--chart-tone-3": "pie chart answer 3 (plum)",
    "--chart-tone-4": "pie chart answer 4 (clay)",
    "--chart-tone-5": "pie chart answer 5 (teal)",
    "--chart-tone-rest": 'the neutral for "Other" and any answer past five',
    "--font-sans": "the whole interface, metadata included",
    "--font-code": "code only: `pre` / `code` in `.prose`, the Studio's `.admin-code`",
    "--shell": "the outer shell `.shell` centres content at",
    "--shell-gutter": "the shell's inline padding",
    "--shell-content": "the shell less two gutters: the widest any content may be",
    "--measure": "the long-form reading measure, about 70 characters of `.prose`",
    "--content-width": "the ordinary outer content column (`.content-shell`)",
    "--reading-width": "the narrower column of reading pages: blog, podcast, wiki",
    "--timeline-day-col": "every timeline's date column",
    "--form-measure": "the column of forms and other mutation surfaces",
    "--space-band": "a band's `padding-block`, and the page header's",
    "--space-1": "spacing step 1",
    "--space-2": "spacing step 2",
    "--space-3": "spacing step 3",
    "--space-4": "spacing step 4",
    "--space-5": "spacing step 5",
    "--space-6": "spacing step 6",
    "--space-7": "spacing step 7",
    "--space-8": "spacing step 8",
    "--drawn-circle": "the lopsided radius of every hand-drawn round mark",
    "--drawn-circle-b": "the drawn circle, second rotation",
    "--drawn-circle-c": "the drawn circle, third rotation",
    "--step-badge-size": "the drawn step badge's diameter (`.step-number`, `.steps-badge`)",
    "--field-edge": "the edge colour of `--border-field`: ink at 52% on the card",
    "--lavender-deep": "status pills, player stripes",
    "--sand": "waitlist and past pills, readonly fields",
    "--olive": "text on `--sand`",
    "--danger-text": "a form field's own error text; validation only",
    "--green-ship": '"you\'ll ship" lines, text on mint pills',
    "--bubble": "the brand bubble: play discs, number discs",
    "--on-bubble": "glyphs and digits on `--bubble`",
    "--clay": "the YouTube platform dot",
    "--gold": "the RSS platform dot",
    "--graph-edge": "the drawn edges of a knowledge graph",
    "--graph-podcast": "the fill of the graph's podcast-type ring node",
    "--art-line": "event art: the portrait ring and pill outline",
    "--art-shadow": "event art: the drawn offset shadow (approved artwork, not for controls)",
    "--border-soft": "every card, panel, popover, media frame, chip and portrait",
    "--border-strong": "things you press or that are drawn: buttons, pill controls, discs",
    "--border-field": "text inputs, selects and textareas",
    "--border-quiet": "a placeholder or the quietest notice (dashed box)",
    "--rule": "a divider between rows or parts inside one block",
    "--seam": "the dashed seam between bands and page sections",
    "--shadow-popover": "the one shadow: the blur under menus, popovers and dialogs",
    "--outline-focus": "every focus ring",
}

_ART_ROLES = {
    "ground": "the picture's ground",
    "shape": "the blob behind the portrait",
    "pill": "the kind pill's fill",
    "pill-ink": "the text on the kind pill",
    "accent": "the date's accent",
}
_CODE_ROLES = {
    "comment": "comments",
    "keyword": "keywords",
    "string": "strings",
    "number": "numbers",
    "function": "function names",
    "property": "properties and attributes",
    "type": "types and classes",
    "constant": "constants",
    "variable": "variables",
    "operator": "operators",
    "punctuation": "punctuation",
    "tag": "markup tags",
    "heading": "headings in markup",
    "success": "added lines and success output",
    "error": "removed lines and error output",
}

#: Families in reading order: (title, one-line rule, name test).  A token belongs
#: to the first family whose test matches; one that matches none fails the build.
FAMILIES: tuple[tuple[str, str, str], ...] = (
    (
        "Type: font families",
        "`--font-sans` everywhere; `--font-code` on code only.",
        r"--font-",
    ),
    (
        "Type: fixed sizes",
        "Every `font-size` is one of these steps or a fluid step below.",
        r"--text-(?:2xs|xs|sm|md|base|lg|xl|2xl|3xl)$",
    ),
    (
        "Type: fluid sizes",
        "Headings and ledes that scale with the viewport.",
        r"--text-",
    ),
    (
        "Type: weight",
        "Quicksand is a 300-700 face; 800 renders as 700, so `--weight-bold` is the top.",
        r"--weight-",
    ),
    ("Type: line height", "Unitless, so it scales with the size it is set on.", r"--leading-"),
    ("Type: letter spacing", "Never positive: no tracked-out labels.", r"--tracking-"),
    (
        "Spacing: scale",
        "Every margin, padding and gap. Reach for a role first.",
        r"--space-\d$",
    ),
    ("Spacing: roles", "Why two things are apart; each aliases a scale step.", r"--space-"),
    (
        "Widths and measures",
        "A page column is one of these; pages do not invent a width.",
        r"--(?:shell|measure|content-width|reading-width|form-measure|entrance-width"
        r"|panel-width|timeline-day-col)",
    ),
    (
        "Control, icon and mark sizes",
        "The fixed sizes of things you press and of drawn marks.",
        r"--(?:control-height|icon-|dot-size|disc-|avatar-|step-badge-size)",
    ),
    (
        "Borders and edges",
        "Content sits in soft frames; only what you press is drawn in ink.",
        r"--(?:border-|rule$|seam$|edge-)",
    ),
    (
        "Radius",
        "The corner of every box; drawn discs use the drawn circle.",
        r"--(?:radius-|drawn-)",
    ),
    (
        "Shadow and focus",
        "One shadow, the popover blur. No raised shadow on a control.",
        r"--(?:shadow-popover|outline-focus|focus-offset)",
    ),
    ("Layers", "Every `z-index`.", r"--z-"),
    ("Motion", "Durations and easings of every transition and animation.", r"--(?:motion-|ease-)"),
    (
        "Opacity and underline",
        "`0` and `1` are states and need no token.",
        r"--(?:opacity-|underline-)",
    ),
    (
        "Colour: grounds and surfaces",
        "What things sit on.",
        r"--(?:cream|lavender|lavender-deep|mint|sand|card|page|page-dark|band-ink-bg|backdrop)$",
    ),
    (
        "Colour: text",
        "Text and the colours named for the surface they sit on.",
        r"--(?:ink|body-text|muted|olive|danger-text|green-text|green-ship|green-deep|on-[a-z-]+)$",
    ),
    (
        "Colour: brand, edges and marks",
        "Actions, links, edges and the fixed marks.",
        r"--(?:green|green-bright|indigo|indigo-soft|bubble|clay|gold|line|line-soft|field-edge"
        r"|focus|shadow-soft)$",
    ),
    (
        "Colour: charts and graph",
        "Data marks, checked for contrast in both themes.",
        r"--(?:chart-|graph-)",
    ),
    (
        "Colour: event art",
        "The drawn event picture's palette per kind. Artwork only.",
        r"--art-",
    ),
    ("Colour: code syntax", "Semantic syntax roles of the highlighter.", r"--code-"),
)


@dataclass(frozen=True)
class Token:
    name: str
    light: str
    dark: str | None
    purpose: str
    restated: str  # "" or the breakpoint note
    uses: int


def _block(source: str, opening: str) -> str:
    """The body of the first rule that opens with ``opening`` at the start of a line."""

    match = re.search(rf"(?m)^{re.escape(opening)}\s*\{{", source)
    if match is None:
        raise SystemExit(f"{TOKEN_SHEET}: no `{opening}` block")
    depth, index = 1, match.end()
    while depth:
        # Comments may hold braces; skip them whole.
        if source.startswith("/*", index):
            index = source.index("*/", index) + 2
            continue
        depth += {"{": 1, "}": -1}.get(source[index], 0)
        index += 1
    return source[match.end() : index - 1]


def _declarations(block: str) -> dict[str, tuple[str, str]]:
    """``name -> (value, trailing comment)`` for one block, in source order."""

    found: dict[str, tuple[str, str]] = {}
    position = 0
    # Walk declaration by declaration so a block comment between two tokens is
    # never read as the first one's trailing comment.
    pattern = re.compile(
        r"(?P<comment>/\*.*?\*/)|(?P<name>--[a-z0-9-]+)\s*:\s*(?P<value>[^;]+);"
        r"(?P<tail>[ \t]*/\*(?P<note>.*?)\*/)?",
        re.S,
    )
    while match := pattern.search(block, position):
        position = match.end()
        if match["name"]:
            value = " ".join(match["value"].split())
            note = " ".join((match["note"] or "").split())
            found[match["name"]] = (value, note)
    return found


def _media_restatements(source: str) -> dict[str, str]:
    """Tokens a ``@media`` block restates on ``:root``: name -> "value at >= bound"."""

    found: dict[str, str] = {}
    for match in re.finditer(
        r"@media \(min-width: (?P<bound>[\d.]+rem)\) \{\s*:root \{(?P<body>[^}]*)\}", source
    ):
        for name, (value, _note) in _declarations(match["body"]).items():
            found[name] = f"`{value}` from {match['bound']} up"
    return found


def _tracked() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"]
        + list(_USE_PATTERNS),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return sorted(path for path in out if not any(part in path for part in _EXCLUDED))


def _use_counts(names: list[str]) -> dict[str, int]:
    counts = dict.fromkeys(names, 0)
    use = re.compile(r"var\(\s*(--[a-z0-9-]+)\s*[,)]")
    for path in _tracked():
        text = (ROOT / path).read_text(encoding="utf-8", errors="ignore")
        for name in use.findall(_COMMENT.sub("", text)):
            if name in counts:
                counts[name] += 1
    return counts


def _purpose(name: str, note: str) -> str:
    if name in PURPOSES:
        return PURPOSES[name]
    if note:
        return note
    if match := re.fullmatch(r"--art-([a-z]+)-(ground|shape|pill|pill-ink|accent)", name):
        return f"{match[1]} art: {_ART_ROLES[match[2]]}"
    if name.startswith("--code-") and name[7:] in _CODE_ROLES:
        return f"syntax: {_CODE_ROLES[name[7:]]}"
    raise SystemExit(
        f"{name} has no purpose: add a trailing /* ... */ comment to its declaration "
        f"in {TOKEN_SHEET}"
    )


def tokens() -> list[Token]:
    """Every token of the canonical blocks, in declaration order."""

    source = (ROOT / TOKEN_SHEET).read_text(encoding="utf-8")
    light = _declarations(_block(source, ":root"))
    composite = _declarations(_block(source, ":root,\nbody"))
    dark = _declarations(_block(source, "body.dark-mode"))
    restated = _media_restatements(source)
    declared = {**light, **composite}
    stray = sorted(set(dark) - set(declared))
    if stray:
        raise SystemExit(f"body.dark-mode restates tokens :root never declares: {stray}")
    counts = _use_counts(list(declared))
    return [
        Token(
            name=name,
            light=value,
            dark=dark[name][0] if name in dark else None,
            purpose=_purpose(name, note),
            # A composite restated only so its var() re-resolves reads the same.
            restated="" if value in restated.get(name, "") else restated.get(name, ""),
            uses=counts[name],
        )
        for name, (value, note) in declared.items()
    ]


def _family_of(name: str) -> str:
    for title, _rule, test in FAMILIES:
        if re.match(test, name):
            return title
    raise SystemExit(
        f"{name} belongs to no family: add it to FAMILIES in scripts/{Path(__file__).name}"
    )


def _cell(value: str) -> str:
    return "`" + value.replace("|", "\\|") + "`"


def render() -> str:
    """The whole reference page."""

    grouped: dict[str, list[Token]] = {title: [] for title, _rule, _test in FAMILIES}
    all_tokens = tokens()
    for token in all_tokens:
        grouped[_family_of(token.name)].append(token)

    lines = [
        "# Design tokens",
        "",
        "<!-- Generated by scripts/build_design_tokens_reference.py from the token blocks of",
        "     core/static/core/css/design-system.css. Do not edit by hand: change the CSS,",
        "     then run `uv run python scripts/build_design_tokens_reference.py`. -->",
        "",
        "The single lookup for every value a page may use. **Consult it before you style",
        "anything.** If the value you need is here, use its token. If it is not, add the token",
        "to the `:root` block of `core/static/core/css/design-system.css` (with a trailing",
        "`/* purpose */` comment, and a `body.dark-mode` value when it is a colour) and rebuild",
        "this page in the same change. Never write the value inline in a page, and never",
        "declare a token in a page's own `<style>`.",
        "",
        "The rules for using the tokens (which border role, which spacing role, the band",
        "system, the components) are in [design-system.md](design-system.md).",
        "",
        f"{len(all_tokens)} tokens in {sum(1 for group in grouped.values() if group)} families. "
        '"Uses" counts',
        "`var(--token)` references in the shipped stylesheets, templates and scripts when this",
        "page was last rebuilt.",
        "",
        "## Families",
        "",
    ]
    for title, _rule, _test in FAMILIES:
        if grouped[title]:
            anchor = re.sub(r"[^a-z0-9 -]", "", title.lower()).replace(" ", "-")
            lines.append(f"- [{title}](#{anchor}) ({len(grouped[title])})")
    lines += ["- [Breakpoints](#breakpoints) (constants, not custom properties)", ""]

    for title, rule, _test in FAMILIES:
        group = grouped[title]
        if not group:
            continue
        lines += [f"## {title}", "", rule, ""]
        themed = any(token.dark is not None for token in group)
        if themed:
            lines += [
                "| Token | Light | Dark | Purpose | Uses |",
                "| --- | --- | --- | --- | --- |",
            ]
        else:
            lines += ["| Token | Value | Purpose | Uses |", "| --- | --- | --- | --- |"]
        for token in group:
            purpose = token.purpose + (f" ({token.restated})" if token.restated else "")
            cells = [_cell(token.name), _cell(token.light)]
            if themed:
                cells.append(_cell(token.dark) if token.dark is not None else "same")
            cells += [purpose.replace("|", "\\|"), str(token.uses)]
            lines.append("| " + " | ".join(cells) + " |")
        if not themed:
            lines += ["", "One value in both themes."]
        lines.append("")

    lines += [
        "## Breakpoints",
        "",
        "`@media` and `@container` cannot read a custom property, so the tiers are constants",
        "written as literals. Use only these bounds, in exactly this spelling (the `.99` twin",
        "for `max-width`, so the two sides never both apply):",
        "",
        "| Tier | Bound | Written as | What changes |",
        "| --- | --- | --- | --- |",
    ]
    lines += [
        f"| {name} | `{bound}` | {pair} | {what} |" for name, bound, pair, what in BREAKPOINTS
    ]
    lines += [
        "",
        "A component that must change at its own width uses a `@container` query on itself,",
        "not a new viewport bound.",
        "",
    ]
    return "\n".join(lines)


def normalise(text: str) -> str:
    """``text`` with every "Uses" cell blanked: what the staleness check compares."""

    return _USES_CELL.sub("| N |", text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; exit 1 if the committed reference is stale (use counts ignored).",
    )
    args = parser.parse_args(argv)
    target = ROOT / REFERENCE
    fresh = render()
    if args.check:
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        if normalise(current) != normalise(fresh):
            print(f"{REFERENCE} is stale: run uv run python scripts/{Path(__file__).name}")
            return 1
        print(f"{REFERENCE} is up to date")
        return 0
    target.write_text(fresh, encoding="utf-8")
    print(f"wrote {REFERENCE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
