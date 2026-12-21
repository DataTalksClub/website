"""The two Academy PDFs: the public program PDF and the full syllabus sent by email.

Both are drawn from the rows the program page itself reads, so neither can
drift from the page.  The public program (``overview.pdf`` and
``overview-de.pdf`` beside each program page) opens with the program's own
overview text (``academy/<slug>-syllabus.yaml``), word for word, then carries
the facts, the outcomes, the weeks, the final project, the prerequisites and
the teacher -- the schedule, curriculum and instructor -- in either language,
from the program's data file and the shared lines of ``academy/shared.yaml``.
The emailed syllabus is the same facts without the overview opening.

Nothing here stores or serves either file.  The overview view
(``academy.views.overview_pdf``) and the build script
(``scripts/build_academy_syllabus_pdfs.py``) ask for the bytes; the syllabus
never has a public address.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from xml.sax.saxutils import escape

from reportlab.platypus import Flowable, Paragraph

from . import pdf
from .presentation import Record, absolute, plain, syllabus_phases, weeks_in

#: The month names the dates are written with, as the overview texts spell them.
MONTHS = {
    "en": (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
    "de": (
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    ),
}
#: How a standing date is written under each language's title.
DATE_FORMAT = {"en": "{day} {month} {year}", "de": "{day}. {month} {year}"}
#: A paragraph that opens with one of these is the document's standing date.
DATE_OPENINGS = ("Last updated", "Stand:")


def long_date(iso_date: str, lang: str) -> str:
    """``2026-11-28`` as the language writes it: 28 November 2026 / 28. November 2026."""

    year, month, day = iso_date.split("-")
    return DATE_FORMAT[lang].format(day=int(day), month=MONTHS[lang][int(month) - 1], year=year)


def _line(shared: Record, key: str, lang: str) -> str:
    """A shared line of the syllabus PDF in one language."""

    return shared["syllabus_pdf"][key][lang]


def _file(record: Record) -> Record:
    return record["data"]["syllabus_file"]


# --- the public program PDF --------------------------------------------------


def overview_text(record: Record, lang: str) -> str:
    """The program's overview text as written, its week count filled in.

    The text is the content repository's own (``overview`` in the program's data
    file); the only mark-up is ``{{ weeks }}``, which becomes the number of
    weeks the program runs.
    """

    weeks = str(weeks_in(record))
    return _file(record)["overview"][lang].replace("{{ weeks }}", weeks)


def overview_blocks(record: Record, lang: str) -> list[Flowable]:
    """The overview text as the document's blocks, its standing date as a meta line."""

    blocks = pdf.markdown(overview_text(record, lang))
    # The standing date opens the text right under the title: drawn as the
    # quiet meta line, so it is read before anything else on the first page.
    held: list[Flowable] = []
    seen_title = False
    for block in blocks:
        if isinstance(block, Paragraph) and block.style.name == "title":
            seen_title = True
        elif seen_title and isinstance(block, Paragraph) and block.text.startswith(DATE_OPENINGS):
            block = Paragraph(block.text, pdf.STYLES["meta"])
            seen_title = False
        held.append(block)
    return held


def program_blocks(record: Record, shared: Record, lang: str) -> list[Flowable]:
    """The public program PDF as the document's blocks, in one language.

    The program's own overview text word for word first (with its standing
    date as the meta line), then the facts, the outcomes, every week, the
    final project, the prerequisites and the teacher -- the schedule,
    curriculum and instructor -- exactly as the emailed syllabus carries them,
    so the public document and the mailed one can never disagree.
    """

    return [
        *overview_blocks(record, lang),
        *syllabus_blocks(record, shared, lang, cover=False),
    ]


def overview(record: Record, shared: Record, lang: str) -> bytes:
    """The public program PDF: facts, schedule, curriculum and instructor."""

    data = record["data"]
    return pdf.render(
        program_blocks(record, shared, lang),
        title=data["program"]["name"],
        folio=pdf.Folio(
            brand=shared["brand"],
            line=absolute(record["public_path"]),
            link=absolute(record["public_path"]),
        ),
        lang=lang,
        subject=plain(data["hero"]["lead"]),
    )


# --- the full syllabus, by email only ------------------------------------------


def _week_table(phases: Sequence[Mapping[str, Any]], headings: Sequence[str]) -> list[Flowable]:
    """The weeks of each phase as a table under its title (Week, Topic, Result)."""

    held: list[Flowable] = []
    for phase in syllabus_phases(phases):
        rows = [[Paragraph(escape(cell), pdf.STYLES["table_head"]) for cell in headings]]
        for week in phase["weeks"]:
            for module in week["modules"]:
                rows.append(
                    [
                        Paragraph(str(module["week"]), pdf.STYLES["table_week"]),
                        Paragraph(escape(module["title"]), pdf.STYLES["table_topic"]),
                        Paragraph(escape(module["produce"]), pdf.STYLES["table_cell"]),
                    ]
                )
        if len(rows) == 1:
            continue
        held.append(pdf.para(phase["title"], "label"))
        held.append(pdf.table(rows))
        held.append(pdf.gap(4))
    return held


def syllabus_blocks(
    record: Record, shared: Record, lang: str, *, cover: bool = True
) -> list[Flowable]:
    """The full syllabus as the document's blocks, in one language.

    English reads the page's own sections; German reads the translations in the
    program's data file (``de``).  Both list every week, the final project
    included, exactly as the page lays them out.  Without the cover (the
    mailed file's own eyebrow, title, subtitle and gap), the blocks are the
    public program PDF's facts onward, after its overview text.
    """

    data = record["data"]
    held_file = _file(record)
    german = held_file.get("de") or {}
    english = lang == "en"
    page_url = absolute(record["public_path"])

    def page_line(key: str, fallback: str) -> str:
        return fallback if english else german.get(key) or fallback

    title = data["program"]["name"] if english else german.get("title") or data["program"]["name"]
    intro = plain(data["hero"]["lead"] if english else german.get("intro") or data["hero"]["lead"])
    outcomes = [
        plain(item)
        for item in (
            data["outcomes"]["items"]
            if english
            else german.get("outcomes") or data["outcomes"]["items"]
        )
    ]
    project = plain(data["project"] if english else german.get("project") or data["project"])
    prerequisites = plain(
        data["prerequisites"] if english else german.get("prerequisites") or data["prerequisites"]
    )

    # The weeks and the final project as the page lays them out: the English
    # record carries them ready-made; the German reads the data file itself.
    phases_en = data["syllabus"]
    capstone_en = data.get("capstone")
    if english:
        phases, capstone = phases_en, capstone_en
        capstone_heading = (capstone_en or {}).get("heading") or shared["project_heading"]
    else:
        phases = [
            {"title": phase["title"]["de"], "modules": _in(phase["modules"], "de")}
            for phase in held_file["syllabus"]
        ]
        held_capstone = held_file.get("capstone")
        capstone = (
            {
                "heading": held_capstone["heading"]["de"],
                "modules": _in(held_capstone["modules"], "de"),
            }
            if held_capstone
            else None
        )
        capstone_heading = (capstone or {}).get("heading") or shared["project_heading"]

    headings = [
        shared["syllabus_pdf"]["table"][column][lang] for column in ("week", "topic", "result")
    ]
    blocks: list[Flowable] = []
    if cover:
        blocks += [
            pdf.eyebrow(_line(shared, "cover", lang)),
            pdf.title(title),
            pdf.subtitle(intro),
            pdf.gap(2),
        ]
    blocks += [
        pdf.para(_line(shared, "facts", lang), "meta"),
        pdf.para(_line(shared, "hours", lang), "meta"),
        pdf.gap(2),
        pdf.para(_line(shared, "funding", lang), "note"),
        pdf.gap(6),
        pdf.rule(space_after=10),
    ]
    blocks += pdf.heading(_line(shared, "outcomes_heading", lang), "outcomes")
    blocks += pdf.bullets(outcomes)
    blocks += pdf.heading(_line(shared, "weeks_heading", lang), "weeks")
    blocks += _week_table(phases, headings)
    blocks += pdf.heading(capstone_heading, "project")
    blocks.append(pdf.para(project))
    blocks += _week_table(
        [{"title": "", "modules": capstone["modules"]}] if capstone else [], headings
    )
    blocks += pdf.heading(_line(shared, "prerequisites_heading", lang), "prerequisites")
    blocks.append(pdf.para(prerequisites))
    blocks += pdf.heading(_line(shared, "page_label", lang), "page")
    blocks.append(pdf.link(page_url))
    blocks.append(pdf.para(_line(shared, "teacher", lang), "body"))
    return blocks


def syllabus(record: Record, shared: Record, lang: str) -> bytes:
    """The full syllabus as a PDF: the first page's facts, then the program week by week."""

    data = record["data"]
    return pdf.render(
        syllabus_blocks(record, shared, lang),
        title=f"{data['program']['name']}: {_line(shared, 'cover', lang)}",
        folio=pdf.Folio(
            brand=shared["brand"],
            line=standing(record, shared, lang),
            link=absolute(record["public_path"]),
        ),
        lang=lang,
        subject=plain(data["hero"]["lead"]),
    )


def standing(record: Record, shared: Record, lang: str) -> str:
    """The line under every page: the standing date, the version, the page's address.

    The version is the first eight marks of the program row's checksum, so it
    changes whenever the content the PDF is drawn from changes.
    """

    held_file = _file(record)
    return _line(shared, "footer", lang).format(
        date=long_date(held_file["last_updated"], lang),
        version=str(record.get("checksum") or "")[:8],
        link=absolute(record["public_path"]),
    )


def _in(modules: Sequence[Mapping[str, Any]], lang: str) -> list[dict[str, Any]]:
    """The data file's weeks in the shape the page draws them in."""

    return [
        {
            "week": module["week"],
            "title": module["title"][lang],
            "produce": module["produce"][lang],
        }
        for module in modules
    ]
