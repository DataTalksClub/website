"""Repair the fenced code blocks synced Markdown writes the way GitHub readers forgive.

Course lessons and FAQ answers are written by many hands (and some by a model),
and three fence spellings recur that strict CommonMark -- the grammar mistune
follows -- reads as prose, so the page shows a stray `````` line and the code
spills out of its block:

* a closing fence indented further than its opening fence (four spaces or more
  is "code", not a closer, so the block runs on through the rest of the page);
* a code line inside a list item's fence written flush left, which ends the list
  item and drops the remaining code and the closing fence into a paragraph;
* a whole FAQ answer wrapped in one `````markdown`` fence, so the answer renders
  as its own source (``unwrap_markdown_fence``).

``normalize_fences`` re-indents only the lines of a fence that has a closing
fence: the closer moves to its opener's indentation and an under-indented code
line is indented to it.  An unclosed fence is left exactly as written, and
nothing outside a fence changes, so the source content is never edited -- only
the text handed to the parser.
"""

from __future__ import annotations

import re

#: An opening fence, after any list markers that start the same line (``- ```bash``).
_FENCE_OPEN = re.compile(
    r"^(?P<lead>[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$"
)
_MARKDOWN_WRAPPER = re.compile(
    r"\A\s*(?P<fence>`{3,}|~{3,})[ \t]*(?:markdown|md)[ \t]*\n"
    r"(?P<body>.*)\n[ \t]*(?P=fence)[ \t]*\s*\Z",
    re.DOTALL | re.IGNORECASE,
)


def _closes(line: str, char: str, length: int) -> bool:
    stripped = line.strip()
    return len(stripped) >= length and set(stripped) == {char}


#: A flush-left line that starts new Markdown structure rather than code: a
#: heading, a list item or another fence with an info string.
_STRUCTURE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]|(?:[-*+]|\d{1,9}[.)])[ \t]|(?:`{3,}|~{3,})[ \t]*\S)"
)


def _closing_line(
    lines: list[str], index: int, indent: str, char: str, length: int
) -> tuple[int | None, int]:
    """The line closing the fence opened at ``index``, or ``None`` and where it stops.

    An under-indented line that starts new structure means the author left the
    fence unclosed, so the search ends there instead of borrowing a later fence.
    """

    for cursor in range(index + 1, len(lines)):
        line = lines[cursor]
        if _closes(line, char, length):
            return cursor, cursor
        if indent and line.strip() and not line.startswith(indent) and _STRUCTURE.match(line):
            return None, cursor
    return None, len(lines)


def normalize_fences(text: str) -> str:
    """Return ``text`` with every closed fence's lines indented to its opener."""

    if "```" not in text and "~~~" not in text:
        return text
    lines = text.split("\n")
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _FENCE_OPEN.match(line)
        # A backtick fence's info string may not hold a backtick: that is inline code.
        if match is None or (match["fence"][0] == "`" and "`" in match["info"]):
            output.append(line)
            index += 1
            continue
        lead = match["lead"]
        # A fence opened after a list marker is indented to the item's content column.
        indent = lead if not lead.strip() else " " * len(lead.expandtabs(4))
        char, length = match["fence"][0], len(match["fence"])
        end, stop = _closing_line(lines, index, indent, char, length)
        if end is None:
            # Unclosed: strict CommonMark already ends it with its container, at the
            # line that starts new structure; resume there, unchanged.
            output.extend(lines[index:stop])
            index = stop
            continue
        output.append(line)
        for body in lines[index + 1 : end]:
            if body.strip() and not body.startswith(indent):
                body = indent + body
            output.append(body)
        output.append(indent + lines[end].strip())
        index = end + 1
    return "\n".join(output)


def unwrap_markdown_fence(text: str) -> str:
    """Return the body of an answer written entirely inside one ``markdown`` fence."""

    match = _MARKDOWN_WRAPPER.match(text)
    return match["body"] if match else text
