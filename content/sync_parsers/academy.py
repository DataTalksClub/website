"""Academy parser: the DataTalks.Club Academy pages from the content repository.

Academy is ordinary editorial content.  ``academy/*.md`` holds one page per
file -- structured frontmatter for the parts a page lays out (hero, outcomes,
sessions, FAQ items, form copy), and a Markdown body for the pages
that are prose (the privacy notice, the Impressum, a session recap, a guide).
``academy/shared.yaml`` holds the copy several pages share: the facts strip, the instructor, the
admission steps, the waitlist form.  The artwork lives in ``images/academy/``
and is published by the media parser like every other editorial image.

A program's weeks are its own file, ``academy/<slug>-syllabus.yaml``: every
week in English and German, the texts of the public overview PDF and the
German of the syllabus PDF sent by email.  The program page's record is built
from both files, so the page and the PDFs read one table and cannot drift
apart.

Each layout has one schema below.  A file that names an unknown layout, misses
a field its layout requires, carries a field its layout does not know, or
points at an image the repository does not hold is refused, so a page cannot
publish half-drawn.  The record keeps the authored values as they are; the
Markdown fields (links in an answer, the legal bodies) are rendered by the
website at read time through the shared sanitizer.

The pages publish at the paths their files declare, all below ``/academy/``.
A repository without ``academy/`` publishes no Academy, and the routes 404.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser

from content import projection_helpers as builder
from content.projection_helpers import ProjectionBuildError

from . import base

SOURCE_SLUG = "dtc-content"
PAGE_KIND = "academy_page"
SHARED_KIND = "academy_shared"
REPOSITORY = "DataTalksClub/content"
Record = Mapping[str, Any]
ROOT = "academy"
SHARED_FILE = "academy/shared.yaml"
SHARED_KEY = "shared"
#: The shared copy is not a page; its row still needs a path of its own.
SHARED_PATH = "/-/academy/shared"
IMAGE_PREFIX = "images/academy/"
LANGUAGES = ("en", "de")
#: A program's own file, beside its page: the weeks in both languages, the
#: overview texts and the German of the page's own sections.
SYLLABUS_FILE = "academy/{slug}-syllabus.yaml"
#: Where the overview texts take their week count from the program's weeks.
WEEKS_SLOT = "{{ weeks }}"

_PATH = re.compile(r"/academy(?:/[a-z0-9][a-z0-9-]*){0,2}/?\Z")
#: Any other page of this site a link may name: a root-relative path of plain
#: segments (the homepage, /courses/, /blog/<post>.html), never "//host".
_SITE_PATH = re.compile(r"/(?:[A-Za-z0-9][A-Za-z0-9._-]*/?)*\Z")
_KEY = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


class Optional:
    """A field the page may leave out."""

    def __init__(self, spec: Any) -> None:
        self.spec = spec


# Leaf specs: "text" a plain string, "markdown" a string that may carry inline
# Markdown, "href" an Academy page, another path on this site, an https URL or
# a mailto link,
# "url" an https URL, "key" a lower-case identifier, "image" a file below
# images/academy/, "document" a PDF below images/academy/, "youtube" an https
# youtube.com or youtu.be video link, "utc" an ISO UTC instant, "date" an ISO
# calendar date (quoted, so YAML keeps it a string), "int", "bool", "lang" a
# language a page is written in, "hreflang" one of those or ``x-default``.
LINK = {"label": "text", "href": "href"}
QUESTION = {"question": "text", "answer": "markdown"}
FACTS = {"label": "text", "items": [{"label": "text", "value": "text"}]}
#: An optional free-form content section authors can add to the home or a
#: program page in DataTalksClub/content without a website deploy.
EXTRA_SECTION = {
    "id": Optional("key"),
    "heading": "text",
    "body": "markdown",
    "links": Optional([LINK]),
}

#: One syllabus module: the week it is taught in, an action-oriented title
#: and the one tangible thing it leaves you with.
MODULE = {
    "week": Optional("int"),
    "title": "text",
    "produce": "text",
    "description": Optional("text"),
    "topics": Optional(["text"]),
}

#: One line of copy in both languages.
LOCALIZED = {"en": "text", "de": "text"}
#: The same module in a program's own file, written in both languages.
WEEK = {"week": "int", "title": LOCALIZED, "produce": LOCALIZED}
#: A choice group's options: the value the backend reads and its label.
CHOICES = [{"value": "key", "label": "text"}]
#: The "send me the syllabus" form, the same shape in both languages.  The
#: language choice says which PDF is sent.  ``questions`` is the short
#: questionnaire in front of the detailed syllabus: when the copy carries it,
#: the form also asks for the reader's name and one answer per question, all
#: required (``academy.signups`` refuses a request without them).  A question's
#: ``key`` and its options' ``value`` are what is stored, so they are the same
#: in both languages.
SYLLABUS_QUESTION = {
    "key": "key",
    "label": "text",
    "placeholder": "text",
    "error": "text",
    "options": CHOICES,
}
SYLLABUS_FORM = {
    "heading": "text",
    "text": "text",
    "name_label": Optional("text"),
    "name_placeholder": Optional("text"),
    "name_error": Optional("text"),
    "questions": Optional([SYLLABUS_QUESTION]),
    "language_label": "text",
    "languages": CHOICES,
    "email_label": "text",
    "email_placeholder": "text",
    "email_error": "text",
    "button": "text",
    "busy": "text",
    "success": "text",
    "failed": "markdown",
    "noscript": "markdown",
    "micro": "text",
    "privacy_label": "text",
}

COMMON = {
    "layout": "key",
    "path": "path",
    "title": "text",
    "description": "text",
    "lang": Optional("lang"),
    "hreflang": Optional("bool"),
    "noindex": Optional("bool"),
    "sitemap": Optional("int"),
    "og_image": Optional("image"),
    # The same page in another language, declared both ways as hreflang
    # alternates (the German Bildungsgutschein guide and its English one);
    # ``x-default`` names the page for readers in neither language.
    "alternates": Optional([{"lang": "hreflang", "path": "path"}]),
}

LAYOUTS: dict[str, dict[str, Any]] = {
    "home": {
        # ``links`` is no longer drawn: the free sessions and the funding
        # guide have chapters of their own (_docs/design/landing-pages.md).
        "hero": {
            "eyebrow": "text",
            "headline": "text",
            "lead": "text",
            "links": Optional([LINK]),
            "funding": Optional("text"),
        },
        # ``compare`` is the link to the page comparing the two programs.
        "tracks": {
            "label": "text",
            "button_prefix": "text",
            "outcomes": ["int"],
            "compare": Optional(LINK),
            "primary": Optional("key"),
            "overview": Optional(["text"]),
            "curriculum": Optional(LINK),
            "planned": Optional(
                {
                    "heading": "text",
                    "link_label": "text",
                    "items": [{**LINK, "description": "text"}],
                }
            ),
        },
        "funding": Optional(
            {
                "heading": "text",
                "paragraphs": ["text"],
                "link": Optional(LINK),
                "links": Optional([LINK]),
            }
        ),
        # The free session series, its dates read from the sessions page.
        "sessions": Optional({"heading": "text", "text": "text", "link_label": "text"}),
        # The chapter listing the Academy's articles (session recaps, guides).
        "articles": Optional(
            {"heading": "text", "intro": Optional("text"), "link_label": Optional("text")}
        ),
        # A few questions from the FAQ page, by their place in its list.
        "faq": Optional({"heading": "text", "picks": ["int"], "link_label": "text"}),
        "extra_sections": Optional([EXTRA_SECTION]),
        "schema": {
            "organization": {"name": "text", "url": "url", "same_as": ["url"]},
            # The programs, by slug, in the order the course list publishes
            # them; it can differ from the order the page draws them in.
            "courses": Optional(["key"]),
        },
    },
    "program": {
        "program": {"slug": "key", "name": "text", "label": "text", "survey_option": "text"},
        "planned_updates": Optional("path"),
        # The three short lines the home page's program card shows; the two
        # programs' cards mirror each other, so each line is about one line.
        "highlights": Optional(["text"]),
        # ``funding`` is the one funding sentence under the lede, the line the
        # Academy home hero carries too.
        "hero": {
            "eyebrow": "text",
            "headline": "text",
            "lead": "text",
            "basis": "text",
            "funding": Optional("text"),
        },
        # ``intro`` is the one sentence under the heading: what the outcomes
        # add up to.
        "outcomes": {"heading": "text", "intro": Optional("text"), "items": ["text"]},
        # The challenge, what the program covers and how the format gets you
        # there.
        "overview": Optional({"heading": "text", "paragraphs": ["text"]}),
        # The job market behind the program, the figures its syllabus PDF
        # carries: a stat row, the postings in each monthly snapshot (drawn
        # as a bar chart), what the postings ask for, the data's source line
        # and the materials the figures come from.
        "market": Optional(
            {
                "heading": "text",
                "intro": "text",
                "stats": [{"label": "text", "value": "text"}],
                "chart": {
                    "heading": "text",
                    "snapshots": [{"label": "text", "postings": "int"}],
                    "note": "text",
                },
                "skills": {"heading": "text", "text": "markdown"},
                "source": "text",
                "materials": Optional(
                    {
                        "heading": "text",
                        "items": [
                            {"title": "text", "text": "text", "label": "text", "href": "url"}
                        ],
                    }
                ),
            }
        ),
        # ``project`` says what you ship; the weeks it is built in, like the
        # syllabus weeks, come from the program's own file (SYLLABUS_FILE).
        "project": "text",
        # The articles a reader of this program goes on to (the comparison
        # guide, the funding guides), above the closing waitlist.
        "related": Optional({"heading": "text", "links": [LINK]}),
        "extra_sections": Optional([EXTRA_SECTION]),
        "fit_first": "text",
        "prerequisites": "text",
        "schema": {
            "start_date": "text",
            "course_modes": ["text"],
            "location": "text",
            "country": "text",
            "instructor": "text",
            "provider": "text",
            "provider_url": "url",
            # The class hours as the page states them, published as the
            # instance's courseWorkload.
            "workload": Optional("text"),
        },
    },
    "sessions": {
        "series": {"name": "text", "calendar_slug": "key", "hero_time": "text"},
        "hero": {
            "eyebrow": "text",
            "headline": "text",
            "lead": "text",
            "button": "text",
            "under_button": Optional("text"),
            # No longer drawn: the host chapter introduces the speaker.
            "speaker_line": Optional("text"),
            "speaker_photo": "image",
            "speaker_alt": "text",
        },
        "sessions": [
            {
                "id": "key",
                "number": "int",
                "date_label": "text",
                "weekday_date": "text",
                "starts": "utc",
                "ends": "utc",
                "title": "text",
                "hero_topic": "text",
                "short_label": "text",
                "description": "text",
                # The public file holds no meeting link; the events carry it.
                "zoom_url": Optional("url"),
                "meetup_url": Optional("url"),
                "hero_time": Optional("text"),
                # The written recap of a session that has happened.
                "recap": Optional(LINK),
                # The calendar SEQUENCE: raised when a published session moves,
                # so calendar clients update the event instead of ignoring it.
                "sequence": Optional("int"),
            }
        ],
        "rsvp_published": Optional("bool"),
        "audience": {
            "heading": "text",
            "intro": "text",
            "items": ["text"],
            "outro": "text",
            "note": "markdown",
        },
        "schedule": {"heading": "text", "after": "text"},
        "host": {"heading": "text", "text": "text"},
        "numbers": {"heading": "text", "items": ["markdown"]},
        "faq": {"heading": "text", "items": [QUESTION]},
        "final": {"heading": "text", "text": "text"},
        # The QR recording form (``_sessions_form.html``) reads only the
        # required fields; the rest is the retired registration form's copy.
        "form": {
            "email_label": "text",
            "email_placeholder": "text",
            "email_error": "text",
            "name_label": "text",
            "sessions_label": Optional("text"),
            "sessions_error": Optional("text"),
            "track_label": Optional("text"),
            "tracks": Optional([{"value": "key", "label": "text"}]),
            "status_label": "text",
            "statuses": [{"value": "key", "label": "text"}],
            "years_label": Optional("text"),
            "based_label": Optional("text"),
            "based": Optional([{"value": "key", "label": "text"}]),
            "bildung_label": Optional("text"),
            "bildung": Optional([{"value": "key", "label": "text"}]),
            "free_text_label": Optional("text"),
            "optin_label": "text",
            "micro": Optional("text"),
            "button": Optional("text"),
            "busy": Optional("text"),
            "failed": Optional("markdown"),
            "noscript": Optional("markdown"),
            "privacy_label": "text",
            "success": Optional(
                {
                    "eyebrow": Optional("text"),
                    "title": Optional("text"),
                    "text": Optional("text"),
                    "rsvp_heading": Optional("text"),
                    "rsvp_text": Optional("text"),
                    "rsvp_button": Optional("text"),
                    "calendar_heading": Optional("text"),
                    "calendar_all": Optional("text"),
                }
            ),
        },
        "calendar": {
            "prodid": "text",
            "uid_domain": "text",
            "stamp": "text",
            "zoom_label": Optional("text"),
            "note": "text",
            "alarm_prefix": "text",
        },
        "footer_links": Optional([LINK]),
        "schema": {
            "location_name": "text",
            "organizer": "text",
            "organizer_url": "url",
            "performer": "text",
        },
    },
    "materials": {
        "heading": "text",
        "text": "text",
        "button": "text",
        "busy": "text",
        "success": "text",
        "failed": "markdown",
        "noscript": "markdown",
        "micro": "text",
    },
    "confirm": {
        "eyebrow": "text",
        "heading": "text",
        "message": "text",
        "back": "text",
        "states": {
            **{
                name: "text"
                for name in (
                    "error_eyebrow",
                    "confirmed_eyebrow",
                    "missing_title",
                    "missing_message",
                    "confirmed_title",
                    "confirmed_message",
                    "invalid_title",
                    "invalid_message",
                    "failed_title",
                    "failed_message",
                )
            },
            # The retired backend's "not configured" state; never shown now.
            "unconfigured_title": Optional("text"),
            "unconfigured_message": Optional("text"),
        },
    },
    "guide": {
        # ``funding_line`` is no longer drawn: the facts strip carries funding.
        "hero": {
            "eyebrow": "text",
            "headline": "text",
            "lead": "text",
            "funding_line": Optional("text"),
        },
        # The German page's pointer to the English page with the same facts.
        "english": Optional({"text": "text", "link": LINK}),
        "facts": FACTS,
        "fit": {
            "heading": "text",
            "for_title": "text",
            "for": ["text"],
            "not_title": "text",
            "not": ["text"],
        },
        "programs": {
            "heading": "text",
            "intro": "text",
            "items": [
                {
                    "slug": "key",
                    "name": "text",
                    "summary": "text",
                    "basis": "text",
                    "button": "text",
                }
            ],
        },
        "guide": {
            "heading": "text",
            "paragraphs": ["text"],
            "steps_title": "text",
            "steps": ["text"],
            "links": [LINK],
        },
        "join": {
            "heading": "text",
            "text": "text",
            "actions": [LINK],
            "sessions_label": "text",
        },
        # Questions drawn above the closing panel and published as FAQPage.
        "faq": Optional({"heading": "text", "items": [QUESTION]}),
    },
    "faq": {
        "eyebrow": "text",
        "heading": "text",
        "lead": "text",
        # No longer drawn: the page's one waitlist action is its closing panel.
        "button": Optional("text"),
        "list_label": "text",
        "items": [QUESTION],
        # The closing waitlist panel under the questions.
        "join": Optional({"heading": "text", "text": "text"}),
    },
    "legal": {"heading": "text"},
    # The index of every article page (session recaps, guides), newest
    # first; the list itself is read from the article pages.
    "articles": {"heading": "text", "lead": "text"},
    # A free-form page read as prose -- a session recap, a guide: a heading
    # and lead over a Markdown body (which may place the named elements of
    # content.article_components), the pages it points on to, and one
    # closing action.  A page that is not a dated piece of writing (the
    # German Bildungsgutschein page) names no author or date.
    "program_updates": {
        "heading": "text",
        "lead": "text",
        "track": "key",
        "interest": "key",
    },
    "article": {
        "eyebrow": "text",
        "heading": "text",
        "lead": "text",
        "author": Optional("text"),
        "published": Optional("date"),
        "related": Optional({"heading": "text", "links": [LINK]}),
        # Questions the article answers, drawn as the site's FAQ folds and
        # published as FAQPage structured data.
        "faq": Optional({"heading": "text", "items": [QUESTION]}),
        # The closing action: the waitlist on the home page unless the article
        # names its own target (a program page's form, a link with campaign
        # parameters) and, optionally, its own label.
        "join": {
            "heading": "text",
            "text": "text",
            "href": Optional("href"),
            "label": Optional("text"),
            # Or one action per program: the first is the primary button.
            "actions": Optional([LINK]),
        },
        # A session recap's recording and slides.  Either one draws the
        # recording frame; without ``recording`` it says the video is coming.
        "recording": Optional("youtube"),
        "slides": Optional("document"),
    },
}

#: The layouts whose page is a Markdown body; every other layout has none.
BODY_LAYOUTS = frozenset({"legal", "article"})

#: A program's own file (SYLLABUS_FILE).  ``syllabus`` holds the taught phases
#: and ``capstone`` the final project's weeks, each module in both languages;
#: ``overview`` is the public program PDF's opening text, with WEEKS_SLOT where
#: the week count goes; ``de`` is the German of the page's own sections for
#: the syllabus PDF.
SYLLABUS_FILE_SCHEMA = {
    "program": "key",
    "last_updated": "date",
    "syllabus": [{"title": LOCALIZED, "modules": [WEEK]}],
    "capstone": Optional({"heading": LOCALIZED, "modules": [WEEK]}),
    "overview": {"en": "markdown", "de": "markdown"},
    "de": {
        "title": "text",
        "intro": "text",
        "highlights": ["text"],
        "prerequisites": "text",
        "project": "text",
        "outcomes": ["text"],
    },
}

SHARED = {
    "brand": "text",
    "contact_email": "text",
    # No longer drawn: the facts strip carries the seats (owner, 2026-11-24).
    "seat_caption": Optional("text"),
    "waitlist_button": "text",
    # The Academy's own bar under the site masthead: its wordmark, tagline and
    # section links (its waitlist action reuses ``waitlist_button``).
    "header": Optional({"wordmark": "text", "tagline": "text", "label": "text", "links": [LINK]}),
    # The program pages' sticky waitlist bar.
    "sticky": Optional({"caption": "text"}),
    # The contact line under the questions, one Markdown sentence.
    "contact": Optional("markdown"),
    "other_track": Optional("text"),
    # Every signup form and its confirmation-pending state say this plainly.
    "confirm_notice": Optional("text"),
    "facts": FACTS,
    # ``instructor_line`` is the hero's credibility line; ``honesty`` (the
    # start line over the form) is no longer drawn.
    "hero": {"instructor_line": Optional("text"), "honesty": Optional("text")},
    "instructor": {
        "heading": "text",
        "paragraphs": ["text"],
        "photo": "image",
        "photo_alt": "text",
        "proof": [LINK],
    },
    # The program pages' final-project chapter heading.
    "project_heading": "text",
    # Interview preparation: its own chapter, after the capstone weeks.
    "interviews": Optional({"heading": "text", "intro": "text", "modules": [MODULE]}),
    # The daily rhythm, start and place, as a short chapter.
    "schedule": Optional({"heading": "text", "paragraphs": ["text"]}),
    "fit": {
        # The band head over the two fit cards.
        "heading": Optional("text"),
        "for_title": "text",
        "not_title": "text",
        "for_shared": ["text"],
        "not": ["markdown"],
    },
    # ``produce_label`` is no longer drawn (each module's outcome reads on
    # its own under the title); still accepted until the content drops it.
    # ``week_label`` is the word in front of each syllabus row's week number.
    # ``paragraphs`` is a longer introduction under the heading's own line,
    # for a syllabus text of more than one sentence.
    "syllabus": {
        "heading": "text",
        "intro": "text",
        "paragraphs": Optional(["text"]),
        "week_label": Optional("text"),
        "produce_label": Optional("text"),
    },
    "funding": Optional(
        {
            "heading": "text",
            "paragraphs": ["text"],
            "link": LINK,
            "guide_link": Optional(LINK),
        }
    ),
    "admission": {
        "heading": "text",
        "body": "text",
        "steps_heading": "text",
        "steps": [{"title": "text", "text": "text"}],
    },
    # An item without an answer takes the program page's own prerequisites.
    "faq": {
        "heading": "text",
        "items": [{"question": "text", "answer": Optional("markdown")}],
    },
    "join": {"heading": "text", "text": "text"},
    # Nothing draws it any more: the Academy has no footer of its own under the
    # site's.  It is still accepted so the content tree can drop it after this
    # parser ships, instead of failing the sync in between.
    "footer": Optional({"links": [LINK], "copyright": "text", "other_track": "text"}),
    # The program pages' downloads: the public overview PDF's link label, and
    # the "send me the syllabus" form in both languages.  The request's source
    # is syllabus-<program>; the form says which language the PDF is sent in.
    "downloads": {
        "overview": {"label": LOCALIZED},
        "syllabus_form": {"en": SYLLABUS_FORM, "de": SYLLABUS_FORM},
    },
    # The full syllabus PDF sent by email: the lines both programs share.  A
    # slot in braces (``{date}``) is filled when the PDF is drawn.
    "syllabus_pdf": {
        "cover": LOCALIZED,
        "facts": LOCALIZED,
        "hours": LOCALIZED,
        "funding": LOCALIZED,
        "outcomes_heading": LOCALIZED,
        "weeks_heading": LOCALIZED,
        "prerequisites_heading": LOCALIZED,
        "table": {"week": LOCALIZED, "topic": LOCALIZED, "result": LOCALIZED},
        "teacher": LOCALIZED,
        "page_label": LOCALIZED,
        "footer": LOCALIZED,
    },
    "signup": {
        "program_label": "text",
        "name_label": "text",
        "name_placeholder": "text",
        "payment_label": "text",
        "payment_placeholder": "text",
        "payment_options": ["text"],
        "payment_error": "text",
        "email_label": "text",
        "email_placeholder": "text",
        "button": "text",
        "busy": "text",
        "email_error": "text",
        "failed": "markdown",
        "noscript": "markdown",
        "micro": "text",
        "privacy_label": "text",
        "success": {
            "eyebrow": "text",
            "title": "text",
            "text": "text",
            "questions_label": "text",
            "questions": [
                {
                    "key": "key",
                    "question": "text",
                    "options": [{"value": "key", "label": "text"}],
                }
            ],
            "answers_error": "text",
            "survey_text": "text",
            "survey_button": "text",
            "survey_url": "url",
        },
    },
}


class _Validator:
    def __init__(self, files: frozenset[str], source_path: str) -> None:
        self.files = files
        self.source_path = source_path

    def fail(self, field: str) -> None:
        base.fail(f"academy field rejected ({field})", self.source_path)

    def value(self, spec: Any, raw: Any, field: str) -> Any:
        if isinstance(spec, dict):
            if not isinstance(raw, dict) or not set(raw) <= set(spec):
                self.fail(field)
            cleaned = {}
            for key, child in spec.items():
                if isinstance(child, Optional):
                    if raw.get(key) is None:
                        continue
                    child = child.spec
                elif key not in raw:
                    self.fail(f"{field}.{key}")
                cleaned[key] = self.value(child, raw[key], f"{field}.{key}")
            return cleaned
        if isinstance(spec, list):
            if not isinstance(raw, list) or not raw:
                self.fail(field)
            return [self.value(spec[0], item, f"{field}[]") for item in raw]
        return self.leaf(spec, raw, field)

    def leaf(self, spec: str, raw: Any, field: str) -> Any:
        if spec == "int":
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                self.fail(field)
            return raw
        if spec == "bool":
            if not isinstance(raw, bool):
                self.fail(field)
            return raw
        try:
            value = builder._string(raw, field=field, maximum=20_000)
        except ProjectionBuildError:
            self.fail(field)
        if spec in {"text", "markdown"}:
            return value
        if spec == "key":
            if not _KEY.fullmatch(value):
                self.fail(field)
        elif spec == "lang":
            if value not in LANGUAGES:
                self.fail(field)
        elif spec == "hreflang":
            if value not in (*LANGUAGES, "x-default"):
                self.fail(field)
        elif spec == "path":
            if not _PATH.fullmatch(value):
                self.fail(field)
        elif spec == "utc":
            if not _UTC.fullmatch(value):
                self.fail(field)
        elif spec == "date":
            if not _DATE.fullmatch(value):
                self.fail(field)
            try:
                date.fromisoformat(value)
            except ValueError:
                self.fail(field)
        elif spec == "url":
            try:
                url = builder._safe_url(value, field=field, optional=False)
            except ProjectionBuildError:
                self.fail(field)
            if not url.startswith("https://"):
                self.fail(field)
        elif spec == "href":
            target = value.split("#", 1)[0]
            if value.startswith("/academy/"):
                if not _PATH.fullmatch(target):
                    self.fail(field)
            elif value.startswith("/"):
                if not _SITE_PATH.fullmatch(target):
                    self.fail(field)
            elif not value.startswith("mailto:"):
                self.leaf("url", value, field)
        elif spec in {"image", "document"}:
            path = PurePosixPath(value)
            if not value.startswith(IMAGE_PREFIX) or ".." in path.parts or value not in self.files:
                self.fail(field)
            if (path.suffix.lower() == ".pdf") != (spec == "document"):
                self.fail(field)
        elif spec == "youtube":
            if not youtube_video_id(value):
                self.fail(field)
        else:  # pragma: no cover - a schema typo, not a source defect
            raise AssertionError(spec)
        return value


def youtube_video_id(url: str) -> str:
    """The video id of an https youtube.com / youtu.be video link, else ``""``."""

    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port:
        return ""
    host = (parsed.hostname or "").removeprefix("www.")
    candidate = ""
    if host == "youtu.be":
        candidate = parsed.path.strip("/")
    elif host in {"youtube.com", "m.youtube.com"}:
        if parsed.path == "/watch":
            candidate = dict(parse_qsl(parsed.query)).get("v", "")
        else:
            prefix, _, rest = parsed.path.strip("/").partition("/")
            if prefix in {"embed", "live", "shorts"}:
                candidate = rest
    return candidate if _YOUTUBE_ID.fullmatch(candidate) else ""


def _video(data: dict[str, Any]) -> dict[str, str] | None:
    video_id = youtube_video_id(data["recording"]) if data.get("recording") else ""
    if not video_id:
        return None
    return {
        "id": video_id,
        "watch_url": f"https://www.youtube.com/watch?v={video_id}",
        "embed_url": f"https://www.youtube-nocookie.com/embed/{video_id}?rel=0",
    }


def _files(checkout) -> frozenset[str]:
    return frozenset(PurePosixPath(str(relative)).as_posix() for relative in checkout.files())


def _provenance(checkout, relative: str, key: str, checksum: str) -> dict[str, str]:
    return builder._provenance(
        repository=REPOSITORY,
        revision=checkout.commit_sha,
        source_path=relative,
        source_key=key,
        checksum=checksum,
    )


def _weeks_follow_on(syllabus: list[dict[str, Any]]) -> bool:
    """Every module names its week, the first is week 1, and no week is skipped.

    A week may hold more than one module, so a module's week is the previous
    module's or the one after it.  A syllabus that names no weeks at all is the
    older module-numbered shape, accepted until the content tree moves over.
    """

    weeks = [module.get("week") for phase in syllabus for module in phase["modules"]]
    if all(week is None for week in weeks):
        return True
    return bool(weeks) and weeks[0] == 1 and _weeks_run_on(weeks)


def _weeks_run_on(weeks: list[Any]) -> bool:
    """Every module names a week, and each is the previous one or the next."""

    if any(week is None for week in weeks):
        return False
    return all(
        later in (earlier, earlier + 1) for earlier, later in zip(weeks, weeks[1:], strict=False)
    )


def parse_page(checkout, relative: str, files: frozenset[str]) -> dict[str, Any]:
    """One validated page record from ``academy/<name>.md``."""

    try:
        metadata, body = builder._frontmatter(base.snapshot_path(checkout, relative))
    except ProjectionBuildError:
        base.fail("academy page front matter rejected", relative)
    layout = metadata.get("layout")
    if layout not in LAYOUTS:
        base.fail("academy page layout rejected", relative)
    validator = _Validator(files, relative)
    data = validator.value({**COMMON, **LAYOUTS[layout]}, metadata, "page")
    if (layout in BODY_LAYOUTS) != bool(body.strip()):
        base.fail("academy page body rejected", relative)
    data["path"] = data["path"].rstrip("/")
    if data.get("planned_updates"):
        data["planned_updates"] = data["planned_updates"].rstrip("/")
    for alternate in data.get("alternates") or []:
        alternate["path"] = alternate["path"].rstrip("/")
    if layout == "program" and data["path"] != f"/academy/{data['program']['slug']}":
        base.fail("academy program path does not match its slug", relative)
    if layout == "sessions":
        ids = [session["id"] for session in data["sessions"]]
        if len(ids) != len(set(ids)) or data["series"]["calendar_slug"] in ids:
            base.fail("academy session ids are not unique", relative)
    checksum = base.checksum_of(checkout, relative)
    key = data["path"]
    return {
        "public_path": data["path"],
        "layout": layout,
        "lang": data.get("lang", "en"),
        "title": data["title"],
        "description": data["description"],
        "og_image": f"/{data['og_image']}" if data.get("og_image") else "",
        "sitemap": data.get("sitemap"),
        "noindex": data.get("noindex", False),
        # The recording a recap embeds, derived from its ``recording`` link.
        "video": _video(data),
        "data": data,
        "body": body.strip(),
        "checksum": checksum,
        "provenance": _provenance(checkout, relative, key, checksum),
    }


def parse_syllabus_file(checkout, slug: str, page: Record, files: frozenset[str]) -> dict:
    """A program's own file (``academy/<slug>-syllabus.yaml``), checked against its page.

    The weeks must run on from week 1, each overview text must take its week
    count from them (WEEKS_SLOT), and the German lists must be as long as the
    page's own, so a translation cannot fall behind its English.
    """

    page_path = f"{ROOT}/{slug}.md"
    relative = SYLLABUS_FILE.format(slug=slug)
    if relative not in files:
        base.fail("academy program page has no syllabus file", page_path)
    try:
        raw = builder._load_yaml(base.snapshot_path(checkout, relative))
    except ProjectionBuildError:
        base.fail("academy syllabus file rejected", relative)
    held = _Validator(files, relative).value(SYLLABUS_FILE_SCHEMA, raw, "syllabus")
    if held["program"] != slug:
        base.fail("academy syllabus file does not name its page's program", relative)
    if not _weeks_follow_on(
        [*held["syllabus"], *([held["capstone"]] if held.get("capstone") else [])]
    ):
        base.fail("academy syllabus weeks do not run 1, 2, 3 in order", relative)
    if len(held["de"]["highlights"]) != len(page.get("highlights") or []):
        base.fail("academy German highlights do not match the page", relative)
    if len(held["de"]["outcomes"]) != len(page["outcomes"]["items"]):
        base.fail("academy German outcomes do not match the page", relative)
    if any(WEEKS_SLOT not in text for text in held["overview"].values()):
        base.fail("academy overview text does not take its week count from the weeks", relative)
    return held


def _in_english(phases: Sequence[Mapping[str, Any]], heading: str = "title") -> list[dict]:
    """The program file's phases in the shape the page draws them in (``syllabus_phases``)."""

    return [
        {heading: phase[heading]["en"], "modules": _modules_in_english(phase["modules"])}
        for phase in phases
    ]


def _modules_in_english(modules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "week": module["week"],
            "title": module["title"]["en"],
            "produce": module["produce"]["en"],
        }
        for module in modules
    ]


def with_syllabus_file(record: dict[str, Any], checkout, files: frozenset[str]) -> dict[str, Any]:
    """A program page's record completed by its syllabus file.

    ``data.syllabus`` and ``data.capstone`` are the English weeks in the shape
    the page has always drawn; ``data.syllabus_file`` is the file as written.
    The row derives from both files, so its change checksum covers the
    finished record and an edit to either file updates it.
    """

    data = record["data"]
    held = parse_syllabus_file(checkout, data["program"]["slug"], data, files)
    data["syllabus"] = _in_english(held["syllabus"])
    capstone = held.get("capstone")
    if capstone:
        data["capstone"] = _in_english([capstone], "heading")[0]
    data["syllabus_file"] = held
    record["checksum"] = base.record_checksum(record["checksum"], record)
    return record


class AcademyPageParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG:
            return []
        base.activate(checkout)
        files = _files(checkout)
        items: list[SourceItem] = []
        programs: set[str] = set()
        for relative in sorted(files):
            path = PurePosixPath(relative)
            if path.parent.as_posix() != ROOT or path.suffix != ".md":
                continue
            if path.name.startswith("_") or path.name.upper() == "README.MD":
                continue
            record = parse_page(checkout, relative, files)
            if record["layout"] == "program":
                with_syllabus_file(record, checkout, files)
                programs.add(record["data"]["program"]["slug"])
            if any(item.key == record["public_path"] for item in items):
                base.fail("academy page path is published twice", relative)
            items.append(
                SourceItem(
                    key=record["public_path"],
                    path=relative,
                    data={"record": record, "checksum": record["checksum"]},
                )
            )
        if items and SHARED_FILE not in files:
            base.fail("academy pages need the shared copy", SHARED_FILE)
        by_path = {item.key: item.data["record"] for item in items}
        for item in items:
            record = item.data["record"]
            if record["layout"] == "program" and (path := record["data"].get("planned_updates")):
                destination = by_path.get(path)
                if (
                    not destination
                    or destination["layout"] != "program_updates"
                    or destination["data"]["track"] != record["data"]["program"]["slug"]
                ):
                    base.fail("academy program updates must target the same program", item.path)
            if record["layout"] == "guide":
                for program in record["data"]["programs"]["items"]:
                    if program["slug"] not in programs:
                        base.fail("academy guide names an unknown program", item.path)
            if record["layout"] == "home":
                courses = record["data"]["schema"].get("courses") or []
                if len(set(courses)) != len(courses) or not set(courses) <= programs:
                    base.fail("academy course list names an unknown program", item.path)
                primary = record["data"]["tracks"].get("primary")
                if primary and primary not in programs:
                    base.fail("academy home names an unknown primary program", item.path)
            if record["layout"] == "program_updates" and record["data"]["track"] not in programs:
                base.fail("academy waitlist names an unknown program", item.path)
        return sorted(items, key=lambda item: item.key)

    def upsert(self, item, source, media):
        record = item.data["record"]
        document, action = base.upsert_document(
            source,
            content_kind=PAGE_KIND,
            stable_key=record["public_path"],
            slug=record["public_path"],
            title=record["title"],
            summary=record["description"],
            public_path=record["public_path"],
            source_path=str(item.path),
            checksum=item.data["checksum"],
            record=record,
        )
        return UpsertResult(document, action)

    def soft_delete_missing(self, seen_keys, source):
        if source.slug != SOURCE_SLUG:
            return 0
        return base.delete_missing(source, PAGE_KIND, seen_keys)


class AcademySharedParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG:
            return []
        files = _files(checkout)
        if SHARED_FILE not in files:
            return []
        raw = builder._load_yaml(base.snapshot_path(checkout, SHARED_FILE))
        data = _Validator(files, SHARED_FILE).value(SHARED, raw, "shared")
        interviews = data.get("interviews")
        if interviews and not _weeks_run_on([m.get("week") for m in interviews["modules"]]):
            base.fail("academy interview weeks do not run on in order", SHARED_FILE)
        checksum = base.checksum_of(checkout, SHARED_FILE)
        record = {
            "data": data,
            "provenance": _provenance(checkout, SHARED_FILE, SHARED_KEY, checksum),
        }
        return [
            SourceItem(
                key=SHARED_KEY,
                path=SHARED_FILE,
                data={"record": record, "checksum": checksum},
            )
        ]

    def upsert(self, item, source, media):
        document, action = base.upsert_document(
            source,
            content_kind=SHARED_KIND,
            stable_key=SHARED_KEY,
            slug=SHARED_KEY,
            title="Academy shared copy",
            summary="",
            public_path=SHARED_PATH,
            source_path=SHARED_FILE,
            checksum=item.data["checksum"],
            record=item.data["record"],
        )
        return UpsertResult(document, action)

    def soft_delete_missing(self, seen_keys, source):
        if source.slug != SOURCE_SLUG:
            return 0
        return base.delete_missing(source, SHARED_KIND, seen_keys)


register_parser(PAGE_KIND, AcademyPageParser())
register_parser(SHARED_KIND, AcademySharedParser())
