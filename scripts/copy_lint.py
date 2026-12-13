"""Copy lint: fail when public template body copy uses a word stylint bans.

The one implementation of the ``Copy Lint`` check.  It extracts public body
copy from Django templates into one Markdown file per template under
``.tmp/copy-lint`` and runs stylint (github.com/alexeygrigorev/stylint) over
that with only its banned-word, banned-phrase and banned-opener rules on.

It runs at every check a push to ``main`` passes, so a template that fails it
is stopped before it lands: the pre-push gate (``scripts/prepush_gate.py``,
through ``scripts/ci.py copy-lint``), the ``test`` job of
``deploy-coolify.yml``, which ``certify-release`` needs, and ``copy-lint.yml``
on a pull request that touches a template.  Until 12 Dec 2026 the lint lived
only inside ``copy-lint.yml``, so nothing ran it before a push, and a
privacy-page rewrite reached ``main`` red (intake 5e31c40e).

Headings are skipped, so only body copy is checked: paragraphs, list items,
card text, callout messages and stage descriptions passed as include
arguments.  Studio, admin, test and style templates are out of scope.
DB-backed copy (course pages, events) is not in the repository and is checked
separately.

``ALLOWED`` lists exact paragraphs that stylint flags but that stay as they
are, each with the reason in a comment above it.  ``LEGAL_TERMS`` is the
narrower allowance a legal page needs for a statutory term.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Collection, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Final

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: The stylint commit the lint runs.  A full SHA, so uv caches the tool and
#: only the first run on a machine needs the network.
STYLINT_REF: Final = "a73e4868d8a3b5382ac7e8e467fe90305afee358"
STYLINT: Final = (
    "uvx",
    "--from",
    f"git+https://github.com/alexeygrigorev/stylint@{STYLINT_REF}",
    "stylint",
)
#: The only stylint rules the lint enforces; every other tag is ignored.
ENFORCED_TAGS: Final = frozenset({"banned-word", "banned-phrase", "banned-opener"})
OUTPUT: Final = ".tmp/copy-lint"

ROOTS: Final = (
    "templates/public",
    "templates/core",
    "templates/events",
    "templates/community_base/public",
    "courses/templates",
    "academy/templates",
    "accounts/templates",
    "course_platform_templates",
    "surveys/templates",
    "partners/templates",
    "core/templates",
)
SKIP_PATH: Final = ("/tests/", "/admin/", "studio", "_styles")
SKIP_TAGS: Final = frozenset(
    {
        "script",
        "style",
        "svg",
        "code",
        "pre",
        "title",
        "option",
        "select",
        "textarea",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)
BLOCK_TAGS: Final = frozenset(
    {
        "p",
        "li",
        "dd",
        "dt",
        "figcaption",
        "blockquote",
        "summary",
        "td",
        "th",
        "div",
        "section",
        "article",
        "label",
        "button",
        "header",
        "footer",
        "ul",
        "ol",
        "br",
    }
)
ARG_KEYS: Final = frozenset({"message", "description", "text", "body", "lede", "intro", "note"})

#: Exact paragraphs that stylint flags but that stay as they are.
ALLOWED: Final = (
    # "reach for" false positive: a heading-like label, not the metaphor.
    "Limit reached for this project",
    # "How our zoomcamp works" step body, rewritten separately by the step-copy owner.
    "Auto-graded answers, a public leaderboard, and deadlines that keep you honest.",
)

#: The legal pages: the one place a statutory term may trip the banned-word
#: list, which reads ``contract`` as the engineering metaphor.
LEGAL_PAGES: Final = "templates/public/legal/"

#: A statutory term a legal page may use, and the neutral text that stands in
#: for it before stylint sees the paragraph.  Each entry is one exact phrase,
#: so the rest of a legal page is still checked and the same phrase anywhere
#: else is still flagged.  stylint itself exempts only "API contract".
LEGAL_TERMS: Final = (
    # GDPR Art. 6(1)(b) names this legal basis "performance of a contract".
    (re.compile(r"\bperformance of a contract\b", re.IGNORECASE), "performance of a X"),
)


class Copy(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SKIP_TAGS:
            self.skip += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS:
            self.skip = max(self.skip - 1, 0)
        elif tag in BLOCK_TAGS:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def extract(
    source: str,
    *,
    allowed: Collection[str] = ALLOWED,
    legal_terms: Sequence[tuple[re.Pattern[str], str]] = (),
) -> list[str]:
    """The paragraphs of one template that the lint checks."""

    s = re.sub(r"{%\s*comment\s*%}.*?{%\s*endcomment\s*%}", "", source, flags=re.S)
    s = re.sub(r"{#.*?#}", "", s, flags=re.S)
    args = [
        v
        for tag in re.findall(r"{%.*?%}", s, flags=re.S)
        for k, v in re.findall(r'(\w+)="([^"{}]+)"', tag)
        if k in ARG_KEYS
    ]
    s = re.sub(r"{{.*?}}", "X", s, flags=re.S)
    s = re.sub(r"{%.*?%}", "\n\n", s, flags=re.S)
    parser = Copy()
    parser.feed(s)
    text = "".join(parser.parts)
    paras = [" ".join(c.split()) for c in re.split(r"\n\s*\n", text)]
    paras += [html.unescape(a) for a in args]
    keep = []
    for p in paras:
        if len(p.split()) < 3 or not re.search(r"[a-z]{3,} [a-z]{2,}", p):
            continue
        if re.search(r"[;{}]|/\*|\*/|:\s*(var|rgba?|calc)\(|\b\d+(px|rem|em)\b", p):
            continue
        if p in allowed:
            continue
        for pattern, replacement in legal_terms:
            p = pattern.sub(replacement, p)
        if p not in keep:
            keep.append(p)
    return keep


def template_paragraphs(path: Path, *, root: Path = PROJECT_ROOT) -> list[str]:
    """The paragraphs of one template, with the legal terms of a legal page stood in."""

    terms = LEGAL_TERMS if path.relative_to(root).as_posix().startswith(LEGAL_PAGES) else ()
    return extract(path.read_text(encoding="utf-8"), legal_terms=terms)


def write_extracts(root: Path, output: Path) -> int:
    """Write one Markdown file per template that has copy; return how many.

    Extracts from an earlier run go first, so a template that moved or was
    deleted is never linted from its stale copy.
    """

    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    written = 0
    for template_root in ROOTS:
        for path in sorted((root / template_root).rglob("*.html")):
            relative = path.relative_to(root).as_posix()
            if any(part in relative for part in SKIP_PATH):
                continue
            paras = template_paragraphs(path, root=root)
            if paras:
                name = relative.replace("/", "__").removesuffix(".html") + ".md"
                (output / name).write_text("\n\n".join(paras) + "\n", encoding="utf-8")
                written += 1
    return written


def stylint_environment() -> dict[str, str]:
    """This process's environment without the variables that pin git to this repository.

    Git exports ``GIT_DIR`` (and, in a worktree, more) to the pre-push hook;
    ``uvx`` resolves stylint with its own git clone, which those variables
    point back at this repository, so the fetch fails inside the hook alone.
    """

    return {
        name: value
        for name, value in os.environ.items()
        if not (name.startswith("GIT_") and name not in GIT_PASSTHROUGH)
    }


#: Git variables that configure git itself rather than name a repository.
GIT_PASSTHROUGH: Final = frozenset(
    {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS", "GIT_TERMINAL_PROMPT"}
)


def ignored_tags() -> str:
    """Every stylint tag but the enforced ones, in the form ``--ignore`` takes."""

    listed = subprocess.run(
        (*STYLINT, "--list-tags"),
        check=True,
        capture_output=True,
        text=True,
        env=stylint_environment(),
    )
    return ",".join(tag for tag in listed.stdout.split() if tag not in ENFORCED_TAGS)


def check(output: Path) -> int:
    """Run stylint over an extract directory; 0 when the copy is clean."""

    command = (*STYLINT, str(output), "--no-next", "--ignore", ignored_tags())
    return subprocess.run(command, check=False, env=stylint_environment()).returncode


def main() -> int:
    output = PROJECT_ROOT / OUTPUT
    if write_extracts(PROJECT_ROOT, output) == 0:
        print(f"copy lint: found no public template copy under {PROJECT_ROOT}", file=sys.stderr)
        return 1
    return check(output)


if __name__ == "__main__":
    raise SystemExit(main())
