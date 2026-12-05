"""Registered source schema of the two historic community-survey exports.

Both are Google Forms CSV exports kept outside the repository
(``~/prod/community-surveys/``). Only column *headers* are recorded here, never a
value. Each column is classified explicitly so a changed export fails loudly
instead of being guessed at.

Kinds: ``timestamp`` (original submission time, M/D/YYYY H:MM:SS, zone not
exported, kept as UTC), ``email`` (purpose-bound contact, never imported),
``text`` (free text, stored, never aggregated), ``multiple`` (comma-joined
choices), ``single`` (everything else).
"""

from __future__ import annotations

from dataclasses import dataclass

SERIES = "community-survey"


@dataclass(frozen=True)
class Edition:
    edition: str
    title: str
    filename: str
    expected_rows: int
    expected_columns: int
    header_sha256: str
    email_columns: tuple[int, ...]
    email_purpose: str
    expected_email_cells: int
    text_columns: tuple[int, ...]
    extra_multiple_columns: tuple[int, ...]

    @property
    def slug(self) -> str:
        return f"{SERIES}-{self.edition}"


EDITIONS: tuple[Edition, ...] = (
    Edition(
        edition="2024-2025",
        title="DataTalks.Club community survey 2024-2025",
        filename="community-survey-2024-2025.csv",
        expected_rows=299,
        expected_columns=64,
        header_sha256="430c4a5eb51c939169e96c8868df01e455358351289e36c07aa22274a7c369ea",
        email_columns=(1,),
        email_purpose="raffle",
        expected_email_cells=257,
        text_columns=(13, 16, 17, 23, 24),
        extra_multiple_columns=(21, 22),
    ),
    Edition(
        edition="2025-2026",
        title="DataTalks.Club community survey 2025-2026",
        filename="community-survey-2025-2026.csv",
        expected_rows=80,
        expected_columns=93,
        header_sha256="341615916bc2e2404d1d0181772a54ba830f4b6916716f600ff8c440c9dfe230",
        email_columns=(2,),
        email_purpose="results_update",
        expected_email_cells=64,
        text_columns=(12, 15, 16, 79, 87),
        extra_multiple_columns=(21, 32, 49, 69, 70, 74, 85, 92),
    ),
)
