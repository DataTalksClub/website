"""The reviewed-content import refuses a season/episode tag that names another recording."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import patch

from django.test import SimpleTestCase

from events.content_import import (
    EventContentImportError,
    ReviewedEventContent,
    ReviewedLink,
    ReviewedProvenance,
    ReviewedSpeaker,
    _validate_podcast_tags,
)

YT = "https://www.youtube.com/watch?v="
OLEG = {
    "season": 3,
    "episode": 5,
    "slug": "data-science-interview-and-cv-guide",
    "public_path": "/podcast/s03/e05-data-science-interview-and-cv-guide",
    "guests": ["olegnovikov"],
    "links": {"youtube": f"{YT}AYi7b-8GPm4"},
}
LIOR = {**OLEG, "episode": 4, "guests": ["liorbarak"], "links": {"youtube": f"{YT}LIORLIORLI1"}}


def _record(episode: int | None, watch: str, speaker: str = "olegnovikov") -> ReviewedEventContent:
    return ReviewedEventContent(
        identity_id=uuid.uuid4(),
        title="What I Learned After Interviewing 300 Data Scientists",
        slug="what-i-learned",
        type="podcast",
        starts_at=datetime(2021, 4, 30, 15, tzinfo=UTC),
        ends_at=None,
        season=3 if episode else None,
        episode=episode,
        description_html="",
        description_text="",
        description_provenance={},
        speakers=(ReviewedSpeaker(key=speaker, name="X", public_path="/people/x.html"),),
        links=(ReviewedLink(label="Watch recording", url=watch),),
        provenance=ReviewedProvenance(
            repository="r", revision="v", source_key="k", source_path="p", checksum="c"
        ),
    )


class PodcastTagValidationTests(SimpleTestCase):
    def _validate(self, record: ReviewedEventContent) -> None:
        with patch("content.podcast_content.ordered_podcasts", return_value=(LIOR, OLEG)):
            _validate_podcast_tags((record,))

    def test_event_394_tagged_with_lior_s3e4_is_refused(self) -> None:
        with self.assertRaisesMessage(EventContentImportError, "podcast_tag_conflict"):
            self._validate(_record(4, f"{YT}AYi7b-8GPm4"))

    def test_the_right_tag_and_an_untagged_event_pass(self) -> None:
        self._validate(_record(5, f"{YT}AYi7b-8GPm4"))
        self._validate(_record(None, f"{YT}AYi7b-8GPm4"))

    def test_a_tag_naming_another_guest_is_refused(self) -> None:
        with self.assertRaises(EventContentImportError):
            self._validate(_record(5, "", speaker="liorbarak"))
