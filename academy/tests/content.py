"""A synthetic Academy content tree, and the sync that publishes it in a test.

The copy is invented test text, shaped like the content repository's
``academy/`` files (``academy/*.md`` pages, each program's
``academy/<slug>-syllabus.yaml``, ``academy/shared.yaml`` and the
``images/academy/`` artwork).  Tests publish it through the real parsers, so
they exercise the same rows a ``sync_content`` run writes.
"""

from __future__ import annotations

import copy
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

PNG = b"\x89PNG\r\n\x1a\nsynthetic"
JPEG = b"\xff\xd8\xffsynthetic\xff\xd9"
SVG = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
PDF = b"%PDF-1.4\nsynthetic\n%%EOF\n"

LINK = {"label": "Synthetic link", "href": "/academy/faq/"}
CONTACT = "test@example.invalid"


def _choice(*values: str) -> list[dict[str, str]]:
    return [{"value": value, "label": f"Option {value}"} for value in values]


def _both(en: str, de: str) -> dict[str, str]:
    """One line of copy in both languages."""

    return {"en": en, "de": de}


#: The syllabus form's questionnaire: each question's key and offered values.
SYLLABUS_QUESTIONS: dict[str, tuple[str, ...]] = {
    "programming_experience": ("under-2-years", "2-to-5-years", "over-5-years"),
    "work_situation": ("employed", "notice-period", "between-jobs", "freelancing", "other"),
}
#: A complete questionnaire, as the form posts it with a syllabus request.
SYLLABUS_ANSWERS: dict[str, str] = {
    "programming_experience": "2-to-5-years",
    "work_situation": "notice-period",
}


#: The job-market block one program carries (academy/ai-engineering.md).
#: The funding sentence one program's hero carries under its lede.
HERO_FUNDING = "Synthetic hero funding sentence."

MARKET: dict[str, Any] = {
    "heading": "Synthetic job market",
    "intro": "Synthetic job market intro.",
    "stats": [
        {"label": "Synthetic postings", "value": "3,000"},
        {"label": "Synthetic companies", "value": "1,200"},
    ],
    "chart": {
        "heading": "Synthetic vacancies per snapshot",
        "snapshots": [
            {"label": "4 Feb", "postings": 500},
            {"label": "27 Mar", "postings": 1000},
            {"label": "6 Nov", "postings": 1500},
        ],
        "note": "Synthetic chart note.",
    },
    "skills": {
        "heading": "Synthetic asks",
        "text": "Synthetic language in **71.6%** of postings.",
    },
    "source": "Synthetic data source, 3,000 job postings.",
    "materials": {
        "heading": "Synthetic materials",
        "items": [
            {
                "title": "Synthetic field guide",
                "text": "the synthetic analysis behind the figures",
                "label": "example.invalid/synthetic-field-guide",
                "href": "https://example.invalid/synthetic-field-guide",
            }
        ],
    },
}


SHARED: dict[str, Any] = {
    "brand": "Synthetic Academy",
    "contact_email": CONTACT,
    "seat_caption": "Synthetic seats",
    "waitlist_button": "Join the synthetic list",
    "header": {
        "wordmark": "Synthetic wordmark",
        "tagline": "Synthetic tagline",
        "label": "Synthetic section",
        "links": [
            {"label": "Synthetic AE", "href": "/academy/agentic-engineering/"},
            {"label": "Synthetic sessions", "href": "/academy/sessions/"},
            {"label": "Synthetic FAQ", "href": "/academy/faq/"},
            {"label": "Synthetic Bildungsgutschein", "href": "/academy/bildungsgutschein/"},
        ],
    },
    "sticky": {"caption": "Synthetic seats, live"},
    "contact": f"Synthetic questions? Write to [{CONTACT}](mailto:{CONTACT}).",
    "other_track": "Synthetic other track?",
    "confirm_notice": "Synthetic important: confirm your email or get nothing.",
    "facts": {
        "label": "Synthetic facts",
        "items": [{"label": "START", "value": "Synthetic start"}],
    },
    "hero": {"instructor_line": "Synthetic instructor line.", "honesty": "Synthetic honesty."},
    "instructor": {
        "heading": "Synthetic instructor",
        "paragraphs": ["Synthetic instructor paragraph."],
        "photo": "images/academy/portrait.jpg",
        "photo_alt": "Synthetic portrait",
        "proof": [
            {"label": "Synthetic proof", "href": "https://example.invalid/proof"},
            {"label": "Synthetic site", "href": "/"},
        ],
    },
    "project_heading": "Synthetic project",
    "interviews": {
        "heading": "Synthetic interviews",
        "intro": "Synthetic interviews intro.",
        "modules": [
            {"week": 4, "title": "Synthetic drills.", "produce": "Synthetic drill result."},
            {"week": 5, "title": "Synthetic mocks.", "produce": "Synthetic mock result."},
        ],
    },
    "schedule": {"heading": "Synthetic schedule", "paragraphs": ["Synthetic schedule text."]},
    "fit": {
        "heading": "Synthetic fit",
        "for_title": "Synthetic for",
        "not_title": "Synthetic not for",
        "for_shared": ["Synthetic shared fit."],
        "not": ["Start with [synthetic courses](https://example.invalid/courses)."],
    },
    "syllabus": {
        "heading": "Synthetic syllabus",
        "intro": "Synthetic intro.",
        "week_label": "Synthetic week",
    },
    "funding": {
        "heading": "Synthetic funding",
        "paragraphs": ["Synthetic funding paragraph."],
        "link": {"label": "Synthetic funding link", "href": "https://example.invalid/funding"},
        "guide_link": {"label": "Synthetic funding guide", "href": "/academy/bildungsgutschein/"},
    },
    "admission": {
        "heading": "Synthetic admission",
        "body": "Synthetic admission body.",
        "steps_heading": "Synthetic steps",
        "steps": [{"title": "Step one.", "text": "Synthetic step."}],
    },
    "faq": {
        "heading": "Synthetic questions",
        "items": [
            {
                "question": "Synthetic shared question?",
                "answer": "See the [privacy notice](/academy/privacy/).",
            },
            {"question": "What do I need to know?"},
        ],
    },
    "join": {"heading": "Synthetic join", "text": "Synthetic join text."},
    "signup": {
        "program_label": "Synthetic program",
        "name_label": "Synthetic name",
        "name_placeholder": "Synthetic placeholder",
        "payment_label": "Synthetic payment",
        "payment_placeholder": "Synthetic choose",
        "payment_options": ["Bildungsgutschein", "Self-funded"],
        "payment_error": "Synthetic payment error.",
        "email_label": "Synthetic email",
        "email_placeholder": "you@example.invalid",
        "button": "Synthetic join",
        "busy": "Synthetic joining",
        "email_error": "Synthetic email error.",
        "failed": f"Synthetic failure, write to [{CONTACT}](mailto:{CONTACT}).",
        "noscript": "Synthetic noscript.",
        "micro": "Synthetic micro.",
        "privacy_label": "Synthetic privacy",
        "success": {
            "eyebrow": "Synthetic inbox",
            "title": "Synthetic confirm your email",
            "text": "Synthetic success text.",
            "questions_label": "Synthetic questions",
            "questions": [
                {
                    "key": "location",
                    "question": "Synthetic where?",
                    "options": _choice("berlin", "germany"),
                },
                {
                    "key": "german_level",
                    "question": "Synthetic German?",
                    "options": _choice("b1", "native"),
                },
            ],
            "answers_error": "Synthetic answer error.",
            "survey_text": "Synthetic survey text.",
            "survey_button": "Synthetic survey",
            "survey_url": "https://example.invalid/survey?usp=pp_url",
        },
    },
    "downloads": {
        "overview": {"label": _both("Synthetic overview (PDF)", "Synthetischer Überblick (PDF)")},
        "syllabus_form": {
            language: {
                "heading": f"Synthetic syllabus form {language}",
                "text": f"Synthetic syllabus form text {language}.",
                "language_label": f"Synthetic language {language}",
                "languages": _choice("en", "de"),
                "name_label": f"Synthetic syllabus name {language}",
                "name_placeholder": f"Synthetic syllabus name placeholder {language}",
                "name_error": f"Synthetic syllabus name error {language}.",
                "questions": [
                    {
                        "key": key,
                        "label": f"Synthetic syllabus question {key} {language}",
                        "placeholder": f"Synthetic syllabus choose {key} {language}",
                        "error": f"Synthetic syllabus question error {key} {language}.",
                        "options": _choice(*values),
                    }
                    for key, values in SYLLABUS_QUESTIONS.items()
                ],
                "email_label": f"Synthetic syllabus email {language}",
                "email_placeholder": f"you-{language}@example.invalid",
                "email_error": f"Synthetic syllabus email error {language}.",
                "button": f"Synthetic syllabus button {language}",
                "busy": f"Synthetic syllabus busy {language}",
                "success": f"Synthetic syllabus success {language}.",
                "failed": (
                    f"Synthetic syllabus failure {language}, "
                    f"write to [{CONTACT}](mailto:{CONTACT})."
                ),
                "noscript": f"Synthetic syllabus noscript {language}.",
                "micro": f"Synthetic syllabus micro {language}.",
                "privacy_label": f"Synthetic syllabus privacy {language}",
            }
            for language in ("en", "de")
        },
    },
    "syllabus_pdf": {
        "cover": _both("Synthetic cover", "Synthetischer Deckel"),
        "facts": _both("Synthetic facts", "Synthetische Fakten"),
        "hours": _both("Synthetic hours", "Synthetische Stunden"),
        "funding": _both("Synthetic funding", "Synthetische Förderung"),
        "outcomes_heading": _both("Synthetic outcomes", "Synthetische Ergebnisse"),
        "weeks_heading": _both("Synthetic weeks", "Synthetische Wochen"),
        "prerequisites_heading": _both("Synthetic prerequisites", "Synthetische Voraussetzungen"),
        "table": {
            "week": _both("Synthetic week", "Synthetische Woche"),
            "topic": _both("Synthetic topic", "Synthetisches Thema"),
            "result": _both("Synthetic result", "Synthetisches Ergebnis"),
        },
        "teacher": _both("Synthetic teacher", "Synthetischer Dozent"),
        "page_label": _both("Synthetic page", "Synthetische Seite"),
        "footer": _both(
            "Synthetic footer {date} {version} {link}",
            "Synthetischer Fuß {date} {version} {link}",
        ),
    },
}


def _program(slug: str, name: str, position: int) -> dict[str, Any]:
    return {
        "layout": "program",
        "path": f"/academy/{slug}/",
        "title": f"{name} synthetic title",
        "description": f"{name} synthetic description.",
        "og_image": f"images/academy/og/{slug}.png",
        "sitemap": position,
        "program": {
            "slug": slug,
            "name": name,
            "label": name[0],
            "survey_option": f"{name[0]}. {name}",
        },
        "hero": {
            "eyebrow": "Synthetic eyebrow",
            "headline": f"{name} synthetic headline",
            "lead": f"{name} synthetic lead.",
            "basis": f"{name} synthetic basis.",
            **({"funding": HERO_FUNDING} if slug == "ai-engineering" else {}),
        },
        "highlights": [f"{name} highlight {n}." for n in range(1, 4)],
        "outcomes": {
            "heading": f"{name} synthetic outcomes",
            "intro": f"{name} synthetic outcomes intro.",
            "items": [f"{name} outcome {n}." for n in range(1, 6)],
        },
        "overview": {
            "heading": f"{name} synthetic overview",
            "paragraphs": [f"{name} synthetic overview paragraph."],
        },
        # One program carries the job-market block; the other draws none.
        **({"market": copy.deepcopy(MARKET)} if slug == "ai-engineering" else {}),
        "project": f"{name} synthetic project.",
        "related": {
            "heading": f"{name} synthetic related",
            "links": [{"label": "Synthetic comparison", "href": "/academy/sessions/recap/"}],
        },
        "fit_first": f"{name} synthetic first fit.",
        "prerequisites": f"{name} synthetic prerequisites.",
        "schema": {
            "start_date": "2027-04",
            "course_modes": ["full-time"],
            "location": "Berlin",
            "country": "DE",
            "instructor": "Synthetic Instructor",
            "provider": "DataTalks.Club",
            "provider_url": "https://datatalks.club",
            "workload": "Synthetic weekdays, 13 weeks",
        },
    }


def _week(number: int, en: str, produce: str, index: int) -> dict[str, Any]:
    """A week in both languages; the German is its own words, never the English."""

    return {
        "week": number,
        "title": _both(en, f"Synthetische Woche {number}, Modul {index}."),
        "produce": _both(produce, f"Synthetisches Ergebnis {index}."),
    }


def _syllabus_file(slug: str, name: str) -> dict[str, Any]:
    """The program's own file (academy/<slug>-syllabus.yaml): the weeks of its
    page, the public overview's texts and the German of its own sections."""

    return {
        "program": slug,
        "last_updated": "2026-11-28",
        "syllabus": [
            {
                "title": _both(f"{name} first group", f"Synthetische erste Gruppe {name}"),
                "modules": [
                    _week(1, f"{name} module one.", "A synthetic result.", 1),
                    _week(2, f"{name} module two.", "Another synthetic result.", 2),
                ],
            },
            {
                "title": _both(f"{name} second group", f"Synthetische zweite Gruppe {name}"),
                "modules": [_week(2, f"{name} module three.", "A third result.", 3)],
            },
        ],
        "capstone": {
            "heading": _both(
                f"{name} synthetic capstone", f"Synthetisches Abschlussprojekt {name}"
            ),
            "modules": [_week(3, f"{name} capstone.", "A capstone.", 4)],
        },
        "overview": {
            "en": (
                f"# {name}\n\nLast updated on 28 November 2026.\n\n"
                "The program runs {{ weeks }} weeks."
            ),
            "de": (
                f"# {name}\n\nStand: 28. November 2026.\n\n"
                "Das Programm dauert {{ weeks }} Wochen."
            ),
        },
        "de": {
            "title": f"Synthetischer Titel {name}",
            "intro": f"Synthetische Einleitung {name}.",
            "highlights": [f"Synthetischer Highlight {number}." for number in range(1, 4)],
            "prerequisites": f"Synthetische Voraussetzungen {name}.",
            "project": f"Synthetisches Projekt {name}.",
            "outcomes": [f"Synthetisches Ergebnis {number}." for number in range(1, 6)],
        },
    }


SYLLABUS_FILES: dict[str, dict[str, Any]] = {
    "agentic-engineering": _syllabus_file("agentic-engineering", "Agentic Engineering"),
    "ai-engineering": _syllabus_file("ai-engineering", "AI Engineering"),
}


def _session(number: int) -> dict[str, Any]:
    return {
        "id": f"session-{number}",
        "number": number,
        "date_label": f"Mon {number} Synthetic",
        "weekday_date": f"Monday {number} Synthetic",
        "starts": f"2026-11-2{number}T16:00:00Z",
        "ends": f"2026-11-2{number}T17:00:00Z",
        "title": f"Synthetic session {number}, a talk",
        "hero_topic": f"Synthetic topic {number}",
        "short_label": f"Synthetic session {number}",
        "description": "Synthetic intro.\n\n- first point\n- second point\n\nSynthetic close.",
        "zoom_url": f"https://example.invalid/zoom/{number}",
        "meetup_url": f"https://example.invalid/meetup/{number}",
    }


PAGES: dict[str, tuple[dict[str, Any], str]] = {
    "index": (
        {
            "layout": "home",
            "path": "/academy/",
            "title": "Synthetic Academy home",
            "description": "Synthetic home description.",
            "og_image": "images/academy/og/home.png",
            "sitemap": 1,
            "hero": {
                "eyebrow": "Synthetic Academy",
                "headline": "Synthetic home headline",
                "lead": "Synthetic home lead.",
                "links": [{"label": "Synthetic sessions link", "href": "/academy/sessions/"}],
            },
            "tracks": {
                "label": "Synthetic tracks",
                "button_prefix": "Read about",
                "outcomes": [1, 3, 5],
            },
            "funding": {
                "heading": "Synthetic home funding",
                "paragraphs": ["Synthetic home funding text."],
                "links": [{"label": "Synthetic home guide", "href": "/academy/bildungsgutschein/"}],
            },
            "sessions": {
                "heading": "Synthetic home sessions",
                "text": "Synthetic home sessions text.",
                "link_label": "Synthetic all sessions",
            },
            "articles": {"heading": "Synthetic articles", "link_label": "Synthetic all articles"},
            "faq": {"heading": "Synthetic home questions", "picks": [1], "link_label": "All"},
            "schema": {
                "organization": {
                    "name": "DataTalks.Club",
                    "url": "https://datatalks.club",
                    "same_as": ["https://example.invalid/profile"],
                },
                "courses": ["ai-engineering", "agentic-engineering"],
            },
        },
        "",
    ),
    "agentic-engineering": (_program("agentic-engineering", "Agentic Engineering", 2), ""),
    "ai-engineering": (_program("ai-engineering", "AI Engineering", 3), ""),
    "sessions": (
        {
            "layout": "sessions",
            "path": "/academy/sessions/",
            "title": "Synthetic sessions title",
            "description": "Synthetic sessions description.",
            "og_image": "images/academy/og/sessions.png",
            "sitemap": 4,
            "series": {
                "name": "Synthetic Series",
                "calendar_slug": "synthetic-series",
                "hero_time": "17:00 Berlin",
            },
            "hero": {
                "eyebrow": "Synthetic sessions eyebrow",
                "headline": "Synthetic Series",
                "lead": "Synthetic sessions lead.",
                "button": "Synthetic choose sessions",
                "under_button": "Synthetic under button.",
                "speaker_line": "Synthetic speaker line.",
                "speaker_photo": "images/academy/portrait.jpg",
                "speaker_alt": "Synthetic speaker",
            },
            "sessions": [
                {
                    **_session(1),
                    "recap": {"label": "Synthetic recap", "href": "/academy/sessions/recap/"},
                },
                _session(2),
                _session(3),
            ],
            "rsvp_published": False,
            "audience": {
                "heading": "Synthetic audience",
                "intro": "Synthetic audience intro:",
                "items": ["Synthetic audience item."],
                "outro": "Synthetic audience outro.",
                "note": "Synthetic [note link](https://example.invalid/note).",
            },
            "schedule": {"heading": "Synthetic schedule", "after": "Synthetic after."},
            "host": {"heading": "Synthetic host", "text": "Synthetic host text."},
            "numbers": {
                "heading": "Synthetic numbers",
                "items": ["Synthetic [number](https://example.invalid/n)."],
            },
            "faq": {
                "heading": "Synthetic session questions",
                "items": [{"question": "Synthetic free?", "answer": "Synthetic yes."}],
            },
            "final": {"heading": "Synthetic choose your sessions", "text": "Synthetic final text."},
            "form": {
                "email_label": "Synthetic session email",
                "email_placeholder": "you@example.invalid",
                "email_error": "Synthetic session email error.",
                "name_label": "Synthetic first name",
                "sessions_label": "Synthetic which sessions?",
                "sessions_error": "Synthetic pick one.",
                "track_label": "Synthetic track?",
                "tracks": _choice("agentic", "ai", "both", "not_sure"),
                "status_label": "Synthetic status?",
                "statuses": _choice("job_hunting", "employed_upskilling", "other"),
                "years_label": "Synthetic years",
                "based_label": "Synthetic based?",
                "based": _choice("berlin", "germany", "outside"),
                "bildung_label": "Synthetic voucher?",
                "bildung": _choice("yes", "no", "dont_know"),
                "free_text_label": "Synthetic learn?",
                "optin_label": "Synthetic opt in",
                "micro": "Synthetic session micro.",
                "button": "Synthetic register",
                "busy": "Synthetic sending",
                "failed": "Synthetic session failure.",
                "noscript": "Synthetic session noscript.",
                "privacy_label": "Synthetic privacy",
                "success": {
                    "eyebrow": "Synthetic inbox",
                    "title": "Synthetic you are in",
                    "text": "Synthetic session success.",
                    "rsvp_heading": "Synthetic RSVP",
                    "rsvp_text": "Synthetic RSVP text.",
                    "rsvp_button": "Synthetic RSVP: {date}",
                    "calendar_heading": "Synthetic calendar",
                    "calendar_all": "Synthetic all sessions",
                },
            },
            "calendar": {
                "prodid": "-//Synthetic//Series//EN",
                "uid_domain": "series.example.invalid",
                "stamp": "20261114T120000Z",
                "zoom_label": "Zoom link:",
                "note": "Synthetic calendar note, with a comma.",
                "alarm_prefix": "Starting in 15 minutes:",
            },
            "schema": {
                "location_name": "Zoom",
                "organizer": "DataTalks.Club",
                "organizer_url": "https://datatalks.club",
                "performer": "Synthetic Speaker",
            },
        },
        "",
    ),
    "sessions-materials": (
        {
            "layout": "materials",
            "path": "/academy/sessions/materials/",
            "title": "Synthetic materials title",
            "description": "Synthetic materials description.",
            "og_image": "images/academy/og/sessions.png",
            "sitemap": 4,
            "heading": "Synthetic get the recording",
            "text": "Synthetic materials text.",
            "button": "Synthetic send recording",
            "busy": "Synthetic sending",
            "success": "Synthetic materials success.",
            "failed": "Synthetic materials failure.",
            "noscript": "Synthetic materials noscript.",
            "micro": "Synthetic materials micro.",
        },
        "",
    ),
    "confirm": (
        {
            "layout": "confirm",
            "path": "/academy/confirm/",
            "title": "Synthetic confirm title",
            "description": "Synthetic confirm description.",
            "noindex": True,
            "eyebrow": "Synthetic confirmation",
            "heading": "Synthetic confirming",
            "message": "Synthetic checking.",
            "back": "Synthetic back",
            "states": {
                "error_eyebrow": "Synthetic error",
                "confirmed_eyebrow": "Synthetic confirmed",
                "missing_title": "Synthetic missing title",
                "missing_message": "Synthetic missing message.",
                "unconfigured_title": "Synthetic unconfigured title",
                "unconfigured_message": "Synthetic unconfigured message.",
                "confirmed_title": "Synthetic confirmed title",
                "confirmed_message": "Synthetic confirmed message.",
                "invalid_title": "Synthetic invalid title",
                "invalid_message": "Synthetic invalid message.",
                "failed_title": "Synthetic failed title",
                "failed_message": "Synthetic failed message.",
            },
        },
        "",
    ),
    "bildungsgutschein": (
        {
            "layout": "guide",
            "path": "/academy/bildungsgutschein/",
            "lang": "de",
            "hreflang": True,
            "alternates": [
                {"lang": "en", "path": "/academy/guides/synthetic/"},
                {"lang": "x-default", "path": "/academy/guides/synthetic/"},
            ],
            "title": "Synthetischer Leitfaden",
            "description": "Synthetische Beschreibung.",
            "sitemap": 5,
            "hero": {
                "eyebrow": "Synthetic Academy",
                "headline": "Synthetischer Leitfaden",
                "lead": "Synthetischer Vorspann.",
                "funding_line": "Synthetische Förderung.",
            },
            "english": {
                "text": "Synthetic: for English, check this page:",
                "link": {"label": "Synthetic English page", "href": "/academy/#funding"},
            },
            "facts": {
                "label": "Synthetische Fakten",
                "items": [{"label": "START", "value": "Synthetisch"}],
            },
            "fit": {
                "heading": "Synthetisch für wen",
                "for_title": "Passend",
                "for": ["Synthetisch passend."],
                "not_title": "Nicht passend",
                "not": ["Synthetisch nicht passend."],
            },
            "programs": {
                "heading": "Synthetische Programme",
                "intro": "Synthetische Einleitung.",
                "items": [
                    {
                        "slug": "agentic-engineering",
                        "name": "Agentic Engineering",
                        "summary": "Synthetische Zusammenfassung.",
                        "basis": "Synthetische Grundlage.",
                        "button": "Synthetisch auf die Liste",
                    }
                ],
            },
            "guide": {
                "heading": "Synthetischer Ratgeber",
                "paragraphs": ["Synthetischer Absatz."],
                "steps_title": "Synthetische Schritte",
                "steps": ["Synthetischer Schritt."],
                "links": [{"label": "Synthetischer Link", "href": "https://example.invalid/guide"}],
            },
            "join": {
                "heading": "Synthetisch beitreten",
                "text": "Synthetischer Text.",
                "actions": [
                    {
                        "label": "Synthetisch Agentic",
                        "href": "/academy/agentic-engineering/#signup-hero",
                    }
                ],
                "sessions_label": "Synthetische Sessions",
            },
            "faq": {
                "heading": "Synthetische Fragen",
                "items": [
                    {
                        "question": "Synthetische Frage eins?",
                        "answer": "Synthetische Antwort eins.",
                    },
                    {
                        "question": "Synthetische Frage zwei?",
                        "answer": "Siehe [die Fragen](/academy/faq/).",
                    },
                ],
            },
        },
        "",
    ),
    "faq": (
        {
            "layout": "faq",
            "path": "/academy/faq/",
            "title": "Synthetic FAQ title",
            "description": "Synthetic FAQ description.",
            "og_image": "images/academy/og/home.png",
            "sitemap": 6,
            "eyebrow": "Synthetic Academy",
            "heading": "Synthetic FAQ",
            "lead": "Synthetic FAQ lead.",
            "list_label": "Synthetic questions and answers",
            "items": [{"question": "Synthetic FAQ question?", "answer": "Synthetic FAQ answer."}],
            "join": {"heading": "Synthetic FAQ closing", "text": "Synthetic FAQ closing text."},
        },
        "",
    ),
    "sessions-recap": (
        {
            "layout": "article",
            "path": "/academy/sessions/recap/",
            "title": "Synthetic recap title",
            "description": "Synthetic recap description.",
            "og_image": "images/academy/og/sessions.png",
            "sitemap": 9,
            "eyebrow": "Synthetic session recap",
            "heading": "Synthetic recap heading",
            "lead": "Synthetic recap lead.",
            "author": "Synthetic Author",
            "published": "2026-11-23",
            "related": {
                "heading": "Synthetic read next",
                "links": [
                    {"label": "Synthetic AE program", "href": "/academy/agentic-engineering/"},
                    {"label": "Synthetic outside link", "href": "https://example.invalid/post"},
                ],
            },
            "faq": {
                "heading": "Synthetic recap questions",
                "items": [{"question": "Synthetic recap question?", "answer": "Synthetic answer."}],
            },
            "join": {"heading": "Synthetic recap closing", "text": "Synthetic recap closing text."},
            "slides": "images/academy/slides/session-1.pdf",
        },
        "## Synthetic recap section\n\n"
        "Synthetic recap body with [a program](/academy/ai-engineering/).\n\n"
        "[Synthetic body action](https://example.invalid/apply){.button}\n\n"
        "- synthetic point\n\n"
        "| Synthetic | Table |\n|---|---|\n| one | two |\n",
    ),
    "guides-synthetic": (
        {
            "layout": "article",
            "path": "/academy/guides/synthetic/",
            "title": "Synthetic guide title",
            "description": "Synthetic guide description.",
            "sitemap": 9,
            "eyebrow": "Synthetic guide",
            "heading": "Synthetic guide heading",
            "lead": "Synthetic guide lead.",
            "author": "Synthetic Author",
            "published": "2026-11-24",
            "join": {
                "heading": "Synthetic guide closing",
                "text": "Synthetic guide closing text.",
                "href": "/academy/ai-engineering/#signup-hero",
                "label": "Synthetic guide action",
            },
        },
        "Synthetic guide body.\n",
    ),
    "guides": (
        {
            "layout": "articles",
            "path": "/academy/guides/",
            "title": "Synthetic articles title",
            "description": "Synthetic articles description.",
            "sitemap": 3,
            "heading": "Synthetic articles index",
            "lead": "Synthetic articles lead.",
        },
        "",
    ),
    "privacy": (
        {
            "layout": "legal",
            "path": "/academy/privacy/",
            "title": "Synthetic privacy title",
            "description": "Synthetic privacy description.",
            "sitemap": 7,
            "heading": "Synthetic privacy",
        },
        "## 1. Synthetic section\n\n"
        "Synthetic body with `utm_*` and [mail](mailto:test@example.invalid).\n",
    ),
    "impressum": (
        {
            "layout": "legal",
            "path": "/academy/impressum/",
            "lang": "de",
            "title": "Synthetisches Impressum",
            "description": "Synthetische Beschreibung.",
            "sitemap": 8,
            "heading": "Synthetisches Impressum",
        },
        "Synthetische Straße 1\\\n10000 Berlin\n",
    ),
}

IMAGES = {
    "images/academy/portrait.jpg": JPEG,
    "images/academy/og/home.png": PNG,
    "images/academy/og/agentic-engineering.png": PNG,
    "images/academy/og/ai-engineering.png": PNG,
    "images/academy/og/sessions.png": PNG,
    "images/academy/qr/session-1.svg": SVG,
    "images/academy/slides/session-1.pdf": PDF,
}


def _dump(value: Any) -> str:
    return yaml.safe_dump(value, allow_unicode=True, sort_keys=False, width=10_000)


def academy_tree(
    pages: dict[str, tuple[dict[str, Any], str]] | None = None,
    shared: dict[str, Any] | None = None,
    syllabus_files: dict[str, dict[str, Any]] | None = None,
) -> dict[str, bytes]:
    """The synthetic tree as relative path -> bytes."""

    tree = {"academy/shared.yaml": _dump(shared or SHARED).encode()}
    for name, (metadata, body) in (pages or PAGES).items():
        text = "---\n" + _dump(metadata) + "---\n" + (f"\n{body}" if body else "")
        tree[f"academy/{name}.md"] = text.encode()
    files = SYLLABUS_FILES if syllabus_files is None else syllabus_files
    for slug, held in files.items():
        tree[f"academy/{slug}-syllabus.yaml"] = _dump(held).encode()
    tree.update(IMAGES)
    return tree


def pages_copy() -> dict[str, tuple[dict[str, Any], str]]:
    return copy.deepcopy(PAGES)


def syllabus_files_copy() -> dict[str, dict[str, Any]]:
    return copy.deepcopy(SYLLABUS_FILES)


def write_tree(tree: dict[str, bytes]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="academy-content-test-"))
    for relative, payload in tree.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root


def git_repository(tree: dict[str, bytes]) -> Path:
    root = write_tree(tree)
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    subprocess.run(("git", "init", "-q", str(root)), check=True)
    subprocess.run(("git", "-C", str(root), "add", "-A"), check=True)
    subprocess.run(("git", "-C", str(root), *identity, "commit", "-q", "-m", "fixture"), check=True)
    return root


def editorial_source():
    from community_base.content_sync.models import ContentSource

    return ContentSource.objects.get_or_create(
        slug="dtc-content",
        defaults={
            "repo_name": "DataTalksClub/content",
            "webhook_secret": "test-secret",
            "max_files": 1000,
        },
    )[0]


def publish(tree: dict[str, bytes] | None = None) -> None:
    """Publish the tree through the Academy and media parsers, as a sync does."""

    from community_base.content_sync.checkout import ImmutableCheckout
    from community_base.content_sync.media import media_store
    from community_base.content_sync.parsers import get_parser

    source = editorial_source()
    with ImmutableCheckout(write_tree(tree or academy_tree()), commit_sha="a" * 40) as checkout:
        for kind in ("academy_shared", "academy_page", "media"):
            parser = get_parser(kind)
            for item in parser.discover(checkout, source):
                if kind == "media" and not item.key.startswith("images/academy/"):
                    continue
                parser.upsert(item, source, media_store())
