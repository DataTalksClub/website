"""The respondent's tree: one card, drawn by the site, rendered by the banner generator.

For every response we plant one tree (the survey intro says so).  A response
with a share id has a public tree page and three renders of the same card
(``surveys/_tree_card.html``): a 1200 x 630 PNG for link previews and feeds, a
1080 x 1080 PNG for square posts and an A4 landscape PDF keepsake.

The site lays the card out itself, with its design system included, and sends
the finished self-contained document to the banner generator's inline-HTML
mode (``core.banner_generator.render_document``).  Each canvas is laid out at
a website-sized CSS viewport and scaled on output, so the design tokens keep
their proportions.  Renders are generated on demand and cached; they depend
only on the response's share id, first name and submission date.
"""

from __future__ import annotations

import base64
import functools
import hashlib
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.safestring import mark_safe

from core import banner_generator

from .models import SurveyResponse

FONT_STATIC_PATH = "core/fonts/quicksand-latin-var.woff2"
CACHE_SECONDS = 30 * 24 * 3600


@dataclass(frozen=True)
class Canvas:
    fmt: str
    width: int
    height: int
    image: dict[str, Any] | None = None
    pdf: dict[str, Any] | None = None
    content_type: str = "image/png"
    filename: str = "datatalks-club-tree.png"


#: kind -> canvas.  The CSS viewport times the scale is the output size:
#: 800 x 420 at 1.5 = 1200 x 630; 600 x 600 at 1.8 = 1080 x 1080; the PDF lays
#: out at 800 px wide and prints on A4 landscape (1123 px) at 1123/800.
CANVASES = {
    "png": Canvas("png", 800, 420, image={"device_scale_factor": 1.5}),
    "square": Canvas(
        "png",
        600,
        600,
        image={"device_scale_factor": 1.8},
        filename="datatalks-club-tree-square.png",
    ),
    "pdf": Canvas(
        "pdf",
        800,
        566,
        pdf={"page_format": "A4", "landscape": True, "scale": round(1123 / 800, 3)},
        content_type="application/pdf",
        filename="datatalks-club-tree.pdf",
    ),
}


class TreeUnavailable(RuntimeError):
    """The renderer is not configured or failed; the tree page still works."""


def site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def survey_url(survey) -> str:
    return f"{site_url()}{reverse('surveys:take', args=[survey.slug])}"


def tree_context(response: SurveyResponse) -> dict[str, str]:
    survey = response.version.survey
    url = survey_url(survey)
    return {
        "survey_label": survey.title,
        "first_name": response.respondent_name,
        "date_label": f"{response.submitted_at:%-d %B %Y}",
        "survey_url": url,
        "survey_url_label": url.split("://", 1)[-1],
    }


def tree_urls(response: SurveyResponse) -> dict[str, str]:
    """Absolute links to the tree page and its renders (empty without a share id)."""

    if response.share_id is None:
        return {}
    slug = response.version.survey.slug
    share = str(response.share_id)
    return {
        "page": f"{site_url()}{reverse('surveys:tree', args=[slug, share])}",
        **{
            kind: f"{site_url()}{reverse('surveys:tree-file', args=[slug, share, kind])}"
            for kind in CANVASES
        },
    }


@functools.cache
def _font_data_url() -> str:
    path = finders.find(FONT_STATIC_PATH)
    if not path:
        return ""
    with open(path, "rb") as handle:  # noqa: PTH123 - a staticfiles finder path
        encoded = base64.b64encode(handle.read()).decode("ascii")
    return f"data:font/woff2;base64,{encoded}"


@functools.cache
def _design_system_css() -> str:
    """The design system's sheet text, inlined: the renderer fetches nothing."""

    from core.templatetags.design_system import CORE_STYLESHEET

    path = finders.find(CORE_STYLESHEET)
    if not path:
        return ""
    with open(path, encoding="utf-8") as handle:  # noqa: PTH123 - a staticfiles finder path
        return handle.read()


def document_html(tree: dict[str, str]) -> str:
    """The self-contained document the renderer receives (no external requests)."""

    return render_to_string(
        "surveys/tree_document.html",
        {
            "tree": tree,
            "font_data_url": _font_data_url(),
            "design_system_css": mark_safe(_design_system_css()),  # noqa: S308 - our own static file
        },
    )


CERTIFICATE_FILENAME = "datatalks-club-tree-certificate.pdf"


def certificate_context(response: SurveyResponse) -> dict[str, str]:
    """The card as the respondent's private certificate: their certificate name on it."""

    return {**tree_context(response), "first_name": response.certificate_name}


def render_certificate(response: SurveyResponse) -> bytes:
    """The A4 PDF of the card made out to ``certificate_name`` (the private email link)."""

    tree = certificate_context(response)
    digest = hashlib.sha256(tree["first_name"].encode()).hexdigest()[:16]
    return _render(tree, "pdf", f"surveys:certificate:{response.pk}:{digest}:{tree['date_label']}")


def render(response: SurveyResponse, kind: str) -> bytes:
    tree = tree_context(response)
    key = f"surveys:tree:{response.share_id}:{kind}:{tree['first_name']}:{tree['date_label']}"
    return _render(tree, kind, key)


def _render(tree: dict[str, str], kind: str, key: str) -> bytes:
    canvas = CANVASES[kind]
    cached = cache.get(key)
    if cached:
        return cached
    try:
        body = banner_generator.render_document(
            document_html(tree),
            fmt=canvas.fmt,
            width=canvas.width,
            height=canvas.height,
            image=canvas.image,
            pdf=canvas.pdf,
        )
    except banner_generator.BannerGeneratorError as error:
        raise TreeUnavailable(error.code) from error
    cache.set(key, body, CACHE_SECONDS)
    return body
