"""Scanners behind the CSS guardrails (core/tests/test_css_guardrails.py).

They read every stylesheet the site ships -- the design system and feature
sheets, the app static CSS, each template's ``<style>`` / ``page_styles`` block
and style partial, and inline ``style=""`` attributes -- and report:

* raw colour literals and raw ``font-family`` / ``border-radius`` values outside
  the token definitions;
* declaration blocks repeated in more than one place, and selectors defined
  twice in the shared sheets;
* page-local rules that restyle a shared component on its own;
* which templates still carry a page ``<style>``.

See _docs/design/design-system.md#css-guardrails.
"""

from __future__ import annotations

import gzip
import hashlib
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED_SHEETS = "core/static/core/css/"

# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #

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
_TEMPLATE_COMMENT = re.compile(r"\{% comment %\}.*?\{% endcomment %\}|\{#.*?#\}", re.S)
_TEMPLATE_TAG = re.compile(r"\{%.*?%\}|\{\{.*?\}\}", re.S)
_STYLE_ELEMENT = re.compile(r"<style\b[^>]*>(.*?)</style>", re.S)
_PAGE_STYLES = re.compile(r"\{% block page_styles %\}(.*?)\{% endblock", re.S)
_ALL_STYLE_BLOCKS = re.compile(
    r"\{% block (?:page_styles|extra_styles|auth_styles) %\}(.*?)\{% endblock", re.S
)
_STYLE_ATTRIBUTE = re.compile(r"\sstyle=\"([^\"]*)\"")


@cache
def tracked(*patterns: str) -> tuple[str, ...]:
    out = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            *patterns,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return tuple(sorted(path for path in out if not any(part in path for part in _EXCLUDED)))


def is_style_partial(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".html") and "_styles" in name


def stylesheet_text(path: str) -> str:
    """The CSS a file contributes, comments and template tags removed."""

    text = (ROOT / path).read_text(encoding="utf-8", errors="ignore")
    if path.endswith(".css"):
        return _COMMENT.sub("", text)
    text = _TEMPLATE_COMMENT.sub("", text)
    if is_style_partial(path):
        css = text
    else:
        css = "\n".join(_STYLE_ELEMENT.findall(text) + _PAGE_STYLES.findall(text))
    return _COMMENT.sub("", _TEMPLATE_TAG.sub("", css))


def css_sources() -> list[str]:
    """Every tracked file that contributes CSS."""

    sheets = [path for path in tracked("*.css")]
    templates = [path for path in tracked("*.html") if stylesheet_text(path).strip()]
    return sheets + templates


def inline_style_attributes(path: str) -> list[str]:
    text = _TEMPLATE_COMMENT.sub("", (ROOT / path).read_text(encoding="utf-8", errors="ignore"))
    return [_TEMPLATE_TAG.sub("", value) for value in _STYLE_ATTRIBUTE.findall(text)]


def all_stylesheet_text(path: str) -> str:
    """All CSS a file contributes, including ``extra_styles`` and ``auth_styles`` blocks."""

    text = (ROOT / path).read_text(encoding="utf-8", errors="ignore")
    if path.endswith(".css"):
        return _COMMENT.sub("", text)
    text = _TEMPLATE_COMMENT.sub("", text)
    if is_style_partial(path):
        css = text
    else:
        css = "\n".join(_STYLE_ELEMENT.findall(text) + _ALL_STYLE_BLOCKS.findall(text))
    return _COMMENT.sub("", _TEMPLATE_TAG.sub("", css))


def all_css_sources() -> list[str]:
    """Every tracked CSS file and every template with any style block."""

    sheets = [path for path in tracked("*.css")]
    templates = [path for path in tracked("*.html") if all_stylesheet_text(path).strip()]
    return sheets + templates


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Rule:
    context: str  # the enclosing @media/@supports prelude, "" at top level
    selector: str
    body: str


def rules(css: str, context: str = "") -> list[Rule]:
    out: list[Rule] = []
    depth = 0
    start = 0
    head = ""
    body_start = 0
    for index, char in enumerate(css):
        if char == "{":
            if depth == 0:
                head = css[start:index].strip()
                body_start = index + 1
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                depth = 0
                start = index + 1
                continue
            if depth == 0:
                body = css[body_start:index]
                start = index + 1
                if head.startswith(("@media", "@supports", "@container", "@layer")):
                    out.extend(rules(body, " ".join(head.split())))
                elif head.startswith("@"):
                    out.append(Rule(context, " ".join(head.split()), body))
                elif head:
                    out.append(Rule(context, " ".join(head.split()), body))
    return out


def declarations(body: str) -> list[tuple[str, str]]:
    out = []
    for part in re.split(r";(?![^(]*\))", body):
        if ":" in part:
            name, value = part.split(":", 1)
            name = name.strip().lower()
            if name and re.fullmatch(r"-?-?[a-z][a-z0-9-]*", name):
                out.append((name, " ".join(value.split())))
    return out


def selector_list(selector: str) -> list[str]:
    items, depth, current = [], 0, ""
    for char in selector:
        depth += char == "("
        depth -= char == ")"
        if char == "," and depth == 0:
            items.append(" ".join(current.split()))
            current = ""
        else:
            current += char
    items.append(" ".join(current.split()))
    return [item for item in items if item]


# --------------------------------------------------------------------------- #
# Token use
# --------------------------------------------------------------------------- #

#: CSS named colours (CSS Color 4), minus the keywords the rules allow.
NAMED_COLOURS = frozenset(
    """aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue
    blueviolet brown burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk
    crimson cyan darkblue darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki
    darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
    darkslateblue darkslategray darkslategrey darkturquoise darkviolet deeppink deepskyblue
    dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite
    gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo ivory khaki
    lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
    lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen
    lightskyblue lightslategray lightslategrey lightsteelblue lightyellow lime limegreen linen
    magenta maroon mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen
    mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream
    mistyrose moccasin navajowhite navy oldlace olive olivedrab orange orangered orchid
    palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru pink plum
    powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown
    seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen
    steelblue tan teal thistle tomato turquoise violet wheat white whitesmoke yellow
    yellowgreen""".split()
)
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_FUNCTION_COLOUR = re.compile(r"\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(", re.I)
_WORD = re.compile(r"(?<![\w-])([a-zA-Z]+)(?![\w-])")
#: Declarations whose value names a colour.
_COLOUR_PROPERTIES = re.compile(
    r"^(color|background(-color)?|border(-(top|right|bottom|left|block|inline)(-(start|end))?)?"
    r"(-color)?|outline(-color)?|fill|stroke|box-shadow|text-shadow|text-decoration(-color)?"
    r"|caret-color|accent-color|column-rule(-color)?|stop-color|flood-color|lighting-color"
    r"|scrollbar-color)$"
)
#: Token definitions: the palette blocks.
TOKEN_BLOCKS = frozenset({":root", "body.dark-mode", ":root, body", "body.dark-mode, body.dark"})


def _is_token_definition(rule: Rule, name: str) -> bool:
    return name.startswith("--") and rule.selector in TOKEN_BLOCKS


def colour_literals_in_value(value: str) -> list[str]:
    found = _HEX.findall(value) + [m.group(0) for m in _FUNCTION_COLOUR.finditer(value)]
    found += [word for word in _WORD.findall(value) if word.lower() in NAMED_COLOURS]
    return found


def colour_violations(path: str) -> list[str]:
    """Raw colours outside the token definitions, as ``selector { property: value }``."""

    found = []
    for rule in rules(stylesheet_text(path)):
        if rule.selector.startswith("@font-face"):
            continue
        for name, value in declarations(rule.body):
            if _is_token_definition(rule, name):
                continue
            if name.startswith("--") or _COLOUR_PROPERTIES.match(name):
                hits = (
                    colour_literals_in_value(value)
                    if not name.startswith("--")
                    else _HEX.findall(value)
                    + [m.group(0) for m in _FUNCTION_COLOUR.finditer(value)]
                )
                found += [f"{rule.selector} {{ {name}: {value} }}" for _ in hits[:1]]
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            for name, value in declarations(attribute):
                if _COLOUR_PROPERTIES.match(name) and colour_literals_in_value(value):
                    found.append(f'style="{name}: {value}"')
    return found


def font_family_violations(path: str) -> list[str]:
    found = []
    for rule in rules(stylesheet_text(path)):
        if rule.selector.startswith("@font-face"):
            continue
        for name, value in declarations(rule.body):
            if name == "font-family" and not re.fullmatch(
                r"var\(--font-(sans|code)\)|inherit|initial|unset", value
            ):
                found.append(f"{rule.selector} {{ font-family: {value} }}")
            if name == "font" and not re.search(r"var\(--font-(sans|code)\)|^inherit$", value):
                found.append(f"{rule.selector} {{ font: {value} }}")
            if name.startswith("--font-") and not _is_token_definition(rule, name):
                found.append(f"{rule.selector} {{ {name}: {value} }}")
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            found += [f'style="{n}: {v}"' for n, v in declarations(attribute) if n == "font-family"]
    return found


_RADIUS_OK = re.compile(r"^(?:(?:var\(--[a-z0-9-]+\)|0|inherit|50%)\s*)+$")
_CARD_SELECTOR = re.compile(r"(?:^|[\s>+~,(])\.(?:card\b|[a-z0-9-]+-card\b)")
_SPACE_DISTRIBUTE = frozenset({"space-between", "space-around", "space-evenly"})
_MULTILINE_MIN_HEIGHT = re.compile(r"\d(?:\.\d+)?\s*(?:em|lh)\b")
_CODE_FONT_USE = re.compile(r"var\(--font-code\)|--font-mono\b|\bmonospace\b|ui-monospace", re.I)
CODE_FONT_SELECTORS = frozenset({".prose code", ".prose pre", ".admin-code", ".inline-code"})
#: Genuine certificate art is the only allowed uppercase/wide-tracked CSS rule.
FAKE_MONO_ALLOWED_SELECTORS = frozenset({".certificate-preview-sheet"})
_WIDE_TRACKING = re.compile(r"^(?:0?\.[0-9]+|[1-9][0-9]*(?:\.[0-9]+)?)(em|rem)$", re.I)


def card_spacing_violations(path: str) -> list[str]:
    """Card rules that stretch internal gaps instead of stacking from the top.

    Catches two anti-patterns:
    1. Vertical flex cards using ``justify-content`` or ``align-content``
       space distribution (``space-between`` / ``space-around`` / ``space-evenly``),
       which pushes text blocks apart on cards with shorter copy.
    2. Multi-line ``min-height`` reservations in ``em`` or ``lh`` units (such as
       ``min-height: 2.5em``, ``min-height: 2lh``, or ``min-height: calc(2 * 1.22em)``),
       which leave blank vertical gaps under one-line headings or statuses.
    """

    found = []
    for rule in rules(stylesheet_text(path)):
        decls = dict(declarations(rule.body))
        if any(_CARD_SELECTOR.search(sel) for sel in selector_list(rule.selector)):
            jc = decls.get("justify-content", "")
            ac = decls.get("align-content", "")
            fd = decls.get("flex-direction", "")
            if fd == "column" and jc in _SPACE_DISTRIBUTE:
                found.append(f"{rule.selector} {{ flex-direction: column; justify-content: {jc} }}")
            if ac in _SPACE_DISTRIBUTE:
                found.append(f"{rule.selector} {{ align-content: {ac} }}")
        min_height = decls.get("min-height", "")
        if min_height and min_height != "1lh" and _MULTILINE_MIN_HEIGHT.search(min_height):
            found.append(f"{rule.selector} {{ min-height: {min_height} }}")
    return found


def monospace_ui_violations(path: str) -> list[str]:
    """Monospace font usage outside genuine code selectors.

    The interface uses ``--font-sans`` everywhere; ``--font-code`` / ``monospace``
    is allowed only on code blocks and inline code selectors in
    ``CODE_FONT_SELECTORS``.  The retired ``--font-mono`` token is forbidden
    everywhere.
    """

    found = []
    for rule in rules(stylesheet_text(path)):
        for name, value in declarations(rule.body):
            if _is_token_definition(rule, name) and name == "--font-code":
                continue
            if name == "--font-mono" or "--font-mono" in value:
                found.append(f"{rule.selector} {{ {name}: {value} }}")
                continue
            if name in ("font-family", "font") and _CODE_FONT_USE.search(value):
                selectors = selector_list(rule.selector)
                if not selectors or not all(sel in CODE_FONT_SELECTORS for sel in selectors):
                    found.append(f"{rule.selector} {{ {name}: {value} }}")
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            for name, value in declarations(attribute):
                if name in ("font-family", "font") and _CODE_FONT_USE.search(value):
                    found.append(f'style="{name}: {value}"')
    return found


def _has_wide_tracking(value: str, threshold: float = 0.06) -> bool:
    match = _WIDE_TRACKING.match(value.strip())
    return bool(match and float(match.group(0)[: -len(match.group(1))]) >= threshold)


def fake_mono_label_violations(path: str) -> list[str]:
    """UI CSS rules using uppercase text-transform (or uppercase + wide tracking).

    Owner decision 2026-12-10: tiny tracked-out all-caps UI labels look like a
    fixed-width/monospace technical font even when set in ``--font-sans``.
    Both monospace fonts and fake-mono uppercase/tracked labels are banned in
    UI chrome outside genuine certificate art (``FAKE_MONO_ALLOWED_SELECTORS``).
    """

    found = []
    for rule in rules(all_stylesheet_text(path)):
        selectors = selector_list(rule.selector)
        if selectors and all(sel in FAKE_MONO_ALLOWED_SELECTORS for sel in selectors):
            continue
        decls = dict(declarations(rule.body))
        tt = decls.get("text-transform", "").lower()
        ls = decls.get("letter-spacing", "")
        if tt == "uppercase":
            if ls and _has_wide_tracking(ls):
                found.append(
                    f"{rule.selector} {{ text-transform: uppercase; letter-spacing: {ls} }}"
                )
            else:
                found.append(f"{rule.selector} {{ text-transform: uppercase }}")
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            decls = dict(declarations(attribute))
            if decls.get("text-transform", "").lower() == "uppercase":
                found.append(f'style="{attribute.strip()}"')
    return found


def radius_violations(path: str) -> list[str]:
    found = []
    for rule in rules(stylesheet_text(path)):
        for name, value in declarations(rule.body):
            if re.fullmatch(r"border(-[a-z]+)*-radius", name) and not _RADIUS_OK.match(value):
                found.append(f"{rule.selector} {{ {name}: {value} }}")
    return found


# --------------------------------------------------------------------------- #
# Duplication
# --------------------------------------------------------------------------- #


def block_hash(body: str) -> str | None:
    decls = sorted(f"{n}:{v}" for n, v in declarations(body) if not n.startswith("--"))
    if len(decls) < 3:
        return None
    return hashlib.sha1(";".join(decls).encode()).hexdigest()[:12]


@cache
def duplicate_blocks() -> dict[str, list[tuple[str, str]]]:
    """Declaration blocks (3+ declarations) written in more than one file."""

    where: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for path in css_sources():
        for rule in rules(stylesheet_text(path)):
            if rule.selector.startswith("@"):
                continue
            digest = block_hash(rule.body)
            if digest:
                where[digest].append((path, rule.selector))
    return {d: uses for d, uses in where.items() if len({path for path, _ in uses}) > 1}


def duplicate_block_counts() -> dict[str, int]:
    """Per file, how many of its rules restate a block another file also writes."""

    counts: dict[str, int] = defaultdict(int)
    for uses in duplicate_blocks().values():
        for path, _selector in uses:
            counts[path] += 1
    return dict(counts)


def repeated_selectors(path: str) -> list[str]:
    """Rules of one sheet written twice: the same selector list in the same context.

    A shared rule for a list of selectors plus each selector's own rule is the
    intended pattern and is not counted; a second ``.x { ... }`` beside the first
    is -- one of the two is either dead or a silent override.
    """

    seen: dict[tuple[str, tuple[str, ...]], int] = defaultdict(int)
    for rule in rules(stylesheet_text(path)):
        if rule.selector.startswith("@"):
            continue
        seen[(rule.context, tuple(selector_list(rule.selector)))] += 1
    return sorted(f"{ctx} {', '.join(sel)}".strip() for (ctx, sel), n in seen.items() if n > 1)


#: The shared components a page must not restyle on their own: a page rule whose
#: selector is nothing but these classes forks the component for that page.
SHARED_COMPONENT = re.compile(
    r"^\.(card|chip(-[a-z]+)?|cta(-[a-z]+)?|pill-button|signup-button|status-pill(-[a-z]+)?"
    r"|filter-pills?|pagination(-[a-z]+)?|field-(input|label|hint)|form-(control|check)"
    r"|panel(-[a-z]+)?|steps-badge|step-number|band-head|band-more|band-link|row-list|list-row"
    r"|archive-row|event-item|stat-tile)$"
)


def page_component_copies(path: str) -> list[str]:
    if path.startswith(SHARED_SHEETS):
        return []
    found = []
    for rule in rules(stylesheet_text(path)):
        for selector in selector_list(rule.selector):
            compounds = re.split(r"\s*[ >+~]\s*", re.sub(r"::?[a-z-]+(\([^)]*\))?", "", selector))
            if compounds and all(
                part
                and all(SHARED_COMPONENT.match(cls) for cls in re.findall(r"\.[a-z][\w-]*", part))
                and re.fullmatch(r"(\.[a-z][\w-]*)+", part)
                for part in compounds
            ):
                found.append(selector)
    return found


# --------------------------------------------------------------------------- #
# Page styles and budgets
# --------------------------------------------------------------------------- #


def templates_with_page_styles() -> list[str]:
    return [
        path
        for path in tracked("*.html")
        if not is_style_partial(path) and stylesheet_text(path).strip()
    ]


def bundle_sizes() -> dict[str, tuple[int, int]]:
    """Minified and gzipped bytes of each shared sheet, as collectstatic ships it."""

    from core.staticfiles import minify_css

    sizes = {}
    for sheet in sorted((ROOT / SHARED_SHEETS).glob("*.css")):
        minified = minify_css(sheet.read_text(encoding="utf-8")).encode("utf-8")
        sizes[sheet.name] = (len(minified), len(gzip.compress(minified, 9, mtime=0)))
    return sizes


# --------------------------------------------------------------------------- #
# Token library: custom properties and raw values of the token families
# --------------------------------------------------------------------------- #

#: The sheet that owns the token library, and the only selectors whose custom
#: properties are tokens (the same set as ``TOKEN_BLOCKS``).
TOKEN_SHEET = "core/static/core/css/design-system.css"
_ANY_STYLE_BLOCK = re.compile(r"\{% block [a-z_]*styles %\}(.*?)\{% endblock", re.S)
_VAR_USE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)\s*([,)])")
_CUSTOM_PROPERTY = re.compile(r"(?<![\w-])(--[a-zA-Z0-9_-]+)\s*:")


def token_scan_text(path: str) -> str:
    """All CSS a file contributes: every ``*styles`` block, ``art_styles`` included."""

    text = (ROOT / path).read_text(encoding="utf-8", errors="ignore")
    if path.endswith(".css"):
        return _COMMENT.sub("", text)
    text = _TEMPLATE_COMMENT.sub("", text)
    if is_style_partial(path):
        css = text
    else:
        css = "\n".join(_STYLE_ELEMENT.findall(text) + _ANY_STYLE_BLOCK.findall(text))
    return _COMMENT.sub("", _TEMPLATE_TAG.sub("", css))


def token_scan_sources() -> list[str]:
    """Every tracked sheet, and every template with a style block or a ``style=""``."""

    sheets = list(tracked("*.css"))
    templates = [
        path
        for path in tracked("*.html")
        if token_scan_text(path).strip() or inline_style_attributes(path)
    ]
    return sheets + templates


def _all_declarations(path: str) -> list[tuple[str, str, str]]:
    """``(selector, property, value)`` for a file's rules and inline ``style=""``."""

    found = []
    for rule in rules(token_scan_text(path)):
        if rule.selector.startswith("@font-face"):
            continue
        found += [(rule.selector, name, value) for name, value in declarations(rule.body)]
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            found += [('style=""', name, value) for name, value in declarations(attribute)]
    return found


def custom_properties_declared(path: str) -> set[str]:
    """Every ``--name`` a file declares, in a rule or an inline ``style=""``."""

    declared = {name for _selector, name, _value in _all_declarations(path) if name[:2] == "--"}
    if path.endswith(".html"):
        for attribute in inline_style_attributes(path):
            declared.update(_CUSTOM_PROPERTY.findall(attribute))
    return declared


_TOKEN_ONLY = r"var\(--{prefix}[a-z0-9-]*\)"
_KEYWORDS = frozenset({"inherit", "initial", "unset", "revert", "revert-layer"})
_NUMBER = re.compile(r"(?<![\w.#-])-?\d*\.?\d+")
_LENGTH = re.compile(
    r"(?<![\w.#-])-?\d*\.?\d+(?:rem|px|em|ch|vw|vh|cqw|cqh|svh|dvh|pt|ex|lh)\b", re.I
)
_PLAIN_VAR = re.compile(r"var\(--[a-zA-Z0-9_-]+\)")
_TIME = re.compile(r"(?<![\w.#-])\d*\.?\d+m?s\b")
_EASING = re.compile(
    r"\b(?:ease(?:-in)?(?:-out)?|linear|step-(?:start|end))\b|cubic-bezier\(|steps\("
)
_SIZE_PROPERTIES = frozenset(
    {
        "width",
        "min-width",
        "max-width",
        "height",
        "min-height",
        "max-height",
        "inline-size",
        "min-inline-size",
        "max-inline-size",
        "block-size",
        "min-block-size",
        "max-block-size",
        "flex-basis",
    }
)
_EDGE_PROPERTIES = re.compile(
    r"^(?:border(?:-(?:top|right|bottom|left|block|inline)(?:-(?:start|end))?)?(?:-width)?"
    r"|outline(?:-width)?|column-rule(?:-width)?)$"
)


def _is_token(value: str, *prefixes: str) -> bool:
    return any(re.fullmatch(_TOKEN_ONLY.format(prefix=prefix), value) for prefix in prefixes)


def _raw_font_size(name: str, value: str) -> bool:
    if name == "font":
        return bool(_LENGTH.search(_PLAIN_VAR.sub("", value)))
    if name != "font-size" or value in _KEYWORDS or value == "0" or _is_token(value, "text-"):
        return False
    # Drawn art sets its lettering in units of the picture, not of the page:
    # the event art's ``--art-u`` and the certificate sheet's ``cqw``.
    if "var(--art-u)" in value:
        return False
    lengths = _LENGTH.findall(value)
    return not (lengths and all(length.lower().endswith("cqw") for length in lengths))


def _raw_keyword_or_number(prefix: str, *idle: str) -> Callable[[str, str], bool]:
    def check(_name: str, value: str) -> bool:
        return not (value in _KEYWORDS or value in idle or _is_token(value, prefix))

    return check


def _raw_motion(_name: str, value: str) -> bool:
    rest = _PLAIN_VAR.sub("", value)
    return bool(_TIME.search(rest) or _EASING.search(rest))


def _raw_length(_name: str, value: str) -> bool:
    return bool(_LENGTH.search(_PLAIN_VAR.sub("", value)))


def _raw_opacity(_name: str, value: str) -> bool:
    return not (value in _KEYWORDS or value in {"0", "1"} or _is_token(value, "opacity-"))


#: The token families without a raw-value guard yet, as ``property test -> is the
#: value raw``.  A value is raw when it writes a literal where the library has (or
#: will have) a token; the drawn-art units and the idle keywords are not raw.
RAW_VALUE_FAMILIES: dict[
    str, tuple[frozenset[str] | re.Pattern[str], Callable[[str, str], bool]]
] = {
    # --text-*: fixed and fluid type steps.
    "font-size": (frozenset({"font-size", "font"}), _raw_font_size),
    # --weight-*
    "font-weight": (frozenset({"font-weight"}), _raw_keyword_or_number("weight-")),
    # --leading-*
    "line-height": (frozenset({"line-height"}), _raw_keyword_or_number("leading-", "normal")),
    # --tracking-*
    "letter-spacing": (
        frozenset({"letter-spacing"}),
        _raw_keyword_or_number("tracking-", "normal"),
    ),
    # --z-*
    "z-index": (frozenset({"z-index"}), _raw_keyword_or_number("z-", "auto")),
    # --motion-* durations and --ease-* curves.
    "motion": (
        frozenset(
            {
                "transition",
                "transition-duration",
                "transition-delay",
                "transition-timing-function",
                "animation",
                "animation-duration",
                "animation-delay",
                "animation-timing-function",
            }
        ),
        _raw_motion,
    ),
    # --control-height*, --icon-*, --dot-size, --disc-*, --avatar-*, the measures
    # and the panel widths.
    "size": (_SIZE_PROPERTIES, _raw_length),
    # --edge-thin / --edge-thick (the --border-* shorthands already carry theirs).
    "edge": (_EDGE_PROPERTIES, _raw_length),
    # --opacity-*; 0 and 1 are states, not steps.
    "opacity": (frozenset({"opacity"}), _raw_opacity),
    # --underline-offset
    "underline-offset": (frozenset({"text-underline-offset"}), _raw_length),
    # --focus-offset*
    "focus-offset": (frozenset({"outline-offset"}), _raw_length),
}


def raw_family_values(path: str, family: str) -> list[str]:
    """Raw declarations of one token family in a file, as ``selector { property: value }``."""

    properties, is_raw = RAW_VALUE_FAMILIES[family]
    found = []
    for selector, name, value in _all_declarations(path):
        if selector in TOKEN_BLOCKS and name.startswith("--"):
            continue
        if isinstance(properties, frozenset):
            matches = name in properties
        else:
            matches = bool(properties.match(name))
        if matches and is_raw(name, value):
            found.append(f"{selector} {{ {name}: {value} }}")
    return found


def raw_family_counts(family: str) -> dict[str, int]:
    """Per file, how many raw declarations of one token family it carries."""

    counts = {path: len(raw_family_values(path, family)) for path in token_scan_sources()}
    return {path: count for path, count in counts.items() if count}


#: Custom properties the stylesheets read but never declare, because a script
#: sets them on the element at run time: name -> the file that writes it.
RUNTIME_PROPERTIES: dict[str, str] = {
    # The scrubber's filled share and the thumb's position.
    "--progress": "templates/public/_podcast_player_script.html",
    "--progress-left": "templates/public/_podcast_player_script.html",
    # The height the analytics banner covers, so the page can pad past it.
    "--consent-banner-space": "core/static/core/analytics_preferences.js",
    # A graph node's or edge's place in the staggered entrance.
    "--i": "core/static/core/home_graph.js",
}

#: Documented component hooks: read with a fallback and deliberately never set
#: by the shared sheets, so one page can override the default.
UNSET_HOOKS: dict[str, str] = {
    "--media-split-art": "the picture track of `.media-split`; defaults to 22rem",
}

#: Sheets with a vocabulary of their own, loaded apart from the design system:
#: a property declared only there does not exist on a design-system page.
SEPARATE_VOCABULARIES: tuple[tuple[str, ...], ...] = (
    # The FAQ site's own theme.
    ("content/faq_assets/",),
    # The adopted course-platform shell's sheets.
    ("courses/static/courses.css", "core/static/core/accessibility.css"),
)


def _vocabulary(path: str) -> tuple[str, ...] | None:
    for group in SEPARATE_VOCABULARIES:
        if path.startswith(group):
            return group
    return None


def _var_scan_text(path: str) -> str:
    """Where a ``var()`` can sit: a whole sheet, or a whole template (SVG attributes too)."""

    text = (ROOT / path).read_text(encoding="utf-8", errors="ignore")
    if not path.endswith(".css"):
        text = _TEMPLATE_COMMENT.sub("", text)
    return _COMMENT.sub("", text)


@cache
def unresolved_custom_properties() -> tuple[tuple[str, str, bool], ...]:
    """``(path, name, has_fallback)`` for each ``var(--name)`` no stylesheet declares.

    A use resolves against the design-system vocabulary (every sheet and template
    outside ``SEPARATE_VOCABULARIES``) plus, inside a separate sheet, that sheet's
    own declarations.
    """

    shared: set[str] = set()
    separate: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for path in token_scan_sources():
        group = _vocabulary(path)
        declared = custom_properties_declared(path)
        if group is None:
            shared |= declared
        else:
            separate[group] |= declared
    found = set()
    for path in (*tracked("*.css"), *tracked("*.html")):
        group = _vocabulary(path)
        known = shared | separate[group] if group else shared
        for name, tail in _VAR_USE.findall(_var_scan_text(path)):
            if name not in known:
                found.add((path, name, tail == ","))
    return tuple(sorted(found))
