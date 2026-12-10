"""Template tags for inline interactive homework question prompts.

Transforms an authored Markdown option list (``<ul>``/``<ol>``) in-place into
interactive radio buttons or checkboxes so options are never drawn twice and
never appear as static bullets (adapted from AI Shipping Labs'
``render_homework_question_prompt``).
"""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser

from django import template
from django.utils.html import escape, strip_tags
from django.utils.safestring import mark_safe

register = template.Library()

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class _Raw:
    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value


class _Element:
    __slots__ = ("tag", "start", "end", "children")

    def __init__(self, tag: str, start: str) -> None:
        self.tag = tag
        self.start = start
        self.end = ""
        self.children: list[_Raw | _Element] = []


class _FragmentParser(HTMLParser):
    """Keep rendered Markdown HTML intact while exposing list items for replacement."""

    def __init__(self, fragment: str) -> None:
        super().__init__(convert_charrefs=False)
        self.roots: list[_Raw | _Element] = []
        self.open_elements: list[_Element] = []
        self.feed(fragment)
        self.close()

    def _current_children(self) -> list[_Raw | _Element]:
        return self.open_elements[-1].children if self.open_elements else self.roots

    def handle_starttag(self, tag: str, attrs) -> None:
        element = _Element(tag, self.get_starttag_text() or f"<{tag}>")
        self._current_children().append(element)
        if tag not in _VOID_TAGS:
            self.open_elements.append(element)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self._current_children().append(_Raw(self.get_starttag_text() or f"<{tag}/>"))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.open_elements) - 1, -1, -1):
            if self.open_elements[index].tag == tag:
                self.open_elements[index].end = f"</{tag}>"
                del self.open_elements[index:]
                return
        self._current_children().append(_Raw(f"</{tag}>"))

    def handle_data(self, data: str) -> None:
        self._current_children().append(_Raw(data))

    def handle_entityref(self, name: str) -> None:
        self._current_children().append(_Raw(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self._current_children().append(_Raw(f"&#{name};"))

    def handle_comment(self, data: str) -> None:
        self._current_children().append(_Raw(f"<!--{data}-->"))

    def handle_decl(self, decl: str) -> None:
        self._current_children().append(_Raw(f"<!{decl}>"))


def _serialize(node: _Raw | _Element) -> str:
    if isinstance(node, _Raw):
        return node.value
    return node.start + "".join(_serialize(child) for child in node.children) + node.end


def _text_content(node: _Raw | _Element) -> str:
    if isinstance(node, _Raw):
        return unescape(strip_tags(node.value))
    return "".join(_text_content(child) for child in node.children)


def _normalized_label(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(strip_tags(value))).strip().casefold()


def _walk_elements(nodes: list[_Raw | _Element]):
    for node in nodes:
        if isinstance(node, _Element):
            yield node
            yield from _walk_elements(node.children)


def _append_attribute(start_tag: str, name: str, value: str) -> str:
    suffix = "/>" if start_tag.endswith("/>") else ">"
    return f'{start_tag[: -len(suffix)]} {name}="{value}"{suffix}'


def _input_html(
    control_type: str,
    input_name: str,
    option_key: str,
    *,
    selected: bool,
    editable: bool,
) -> str:
    value = escape(str(option_key))
    name_attr = f' name="{escape(input_name)}"' if input_name else ""
    checked = " checked" if selected else ""
    disabled = "" if editable else " disabled"
    autosave = " data-answer-input" if editable else ""
    return (
        f'<input class="eh-inline-control" type="{control_type}"{name_attr} '
        f'value="{value}"{autosave}{checked}{disabled}>'
    )


def _replace_option_item(
    item: _Element,
    option_key: str,
    *,
    control_type: str,
    input_name: str,
    selected: bool,
    editable: bool,
) -> None:
    item.start = _append_attribute(item.start, "data-eh-option", "true")
    content = "".join(_serialize(child) for child in item.children)
    item.children = [
        _Raw(
            '<label class="eh-inline-option">'
            + _input_html(
                control_type,
                input_name,
                option_key,
                selected=selected,
                editable=editable,
            )
            + '<span class="eh-inline-option-content">'
        ),
        _Raw(content),
        _Raw("</span></label>"),
    ]


def _matching_option_list(roots: list[_Raw | _Element], options):
    expected = {_normalized_label(option.label): option for option in options}
    best = None
    for element in _walk_elements(roots):
        if element.tag not in {"ol", "ul"}:
            continue
        items = [
            child for child in element.children if isinstance(child, _Element) and child.tag == "li"
        ]
        matched: dict[str, _Element] = {}
        for item in items:
            normalized = _normalized_label(_text_content(item))
            if normalized in expected and normalized not in matched:
                matched[normalized] = item
        if best is None or len(matched) > len(best[1]):
            best = (element, matched)
    return best if best and best[1] else None


def _option_li(
    option,
    *,
    control_type: str,
    input_name: str,
    selected: bool,
    editable: bool,
) -> str:
    return (
        '<li data-eh-option="true"><label class="eh-inline-option">'
        + _input_html(
            control_type,
            input_name,
            option.key,
            selected=selected,
            editable=editable,
        )
        + f'<span class="eh-inline-option-content">{escape(option.label)}</span>'
        "</label></li>"
    )


@register.simple_tag
def render_embedded_question_prompt(row, mode: str, editable: bool):
    """Render a question's prompt with choice/checkbox controls inline.

    When the authored Markdown contains a ``<ul>``/``<ol>`` whose items match
    the question's options, each item is transformed in-place into a radio or
    checkbox control.  Otherwise, the inline control list is appended after the
    prompt text.  In read-only/public modes the inputs are rendered disabled
    (and public/blocked modes omit ``name="answer-..."``).
    """

    question = row.question
    if row.prompt_html:
        prompt_html = str(row.prompt_html)
    else:
        prompt_html = f'<p class="eh-text">{escape(question.text)}</p>'

    if question.kind not in {"choice", "checkbox"} or not question.options:
        return mark_safe(prompt_html)

    control_type = "checkbox" if question.kind == "checkbox" else "radio"
    input_name = f"answer-{question.key}" if mode not in {"public", "blocked"} else ""
    parser = _FragmentParser(prompt_html)
    option_map = {_normalized_label(option.label): option for option in question.options}
    list_match = _matching_option_list(parser.roots, question.options)
    matched_labels: set[str] = set()

    if list_match:
        target_list, matched_items = list_match
        target_list.start = _append_attribute(target_list.start, "data-eh-option-list", "true")
        for label, item in matched_items.items():
            option = option_map[label]
            _replace_option_item(
                item,
                option.key,
                control_type=control_type,
                input_name=input_name,
                selected=option.key in row.selected,
                editable=editable,
            )
            matched_labels.add(label)
        for label, option in option_map.items():
            if label not in matched_labels:
                target_list.children.append(
                    _Raw(
                        _option_li(
                            option,
                            control_type=control_type,
                            input_name=input_name,
                            selected=option.key in row.selected,
                            editable=editable,
                        )
                    )
                )
    else:
        controls = [
            _option_li(
                option,
                control_type=control_type,
                input_name=input_name,
                selected=option.key in row.selected,
                editable=editable,
            )
            for option in question.options
        ]
        parser.roots.append(
            _Raw(
                '<ul class="eh-option-fallback" data-eh-option-list="true">'
                + "".join(controls)
                + "</ul>"
            )
        )

    return mark_safe("".join(_serialize(node) for node in parser.roots))
