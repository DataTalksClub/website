"""The admin events API (and so ``dtc events create/update``) sets and reads the cohort."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from event_registrants.models import EventCohort
from events.tests.cohort_fixtures import CohortFixture


class AdminServiceTests(CohortFixture):
    """The admin events API (and so ``dtc events create/update``) sets and reads the cohort."""

    def test_create_with_cohort_and_host_then_update_and_clear(self) -> None:
        from events.admin_services import create_event, update_event
        from test_support.event_pictures import TEST_PICTURE_PAYLOAD

        start = (timezone.now() + timedelta(days=12)).replace(microsecond=0)
        created = create_event(
            {
                "picture": TEST_PICTURE_PAYLOAD,
                "title": "DE Zoomcamp 2027 Launch Stream",
                "type": "webinar",
                "description": "Launch.",
                "start_datetime": start.isoformat(),
                "speakers": ["synthetic-speaker"],
                "cohort": "de-zoomcamp/2027",
                "cohort_qna_host": True,
            }
        )["event"]
        self.assertEqual(created["cohort"]["ref"], "de-zoomcamp/2027")
        self.assertTrue(created["cohort"]["hosts_qna"])
        self.assertTrue(created["qna_shared"])
        own_path = f"/events/{created['public_id']}/{created['slug']}/qna/"
        self.assertTrue(created["qna_url"].endswith(own_path))

        joined = update_event({"cohort": "de-zoomcamp/2027"}, event_id=self.first.content_id)
        self.assertEqual(joined["event"]["qna_url"], created["qna_url"])
        self.assertFalse(joined["event"]["cohort"]["hosts_qna"])

        moved = update_event({"cohort_qna_host": True}, event_id=self.first.content_id)
        self.assertTrue(moved["event"]["cohort"]["hosts_qna"])
        self.assertEqual(EventCohort.objects.filter(hosts_cohort_qna=True).count(), 1)

        cleared = update_event({"cohort": ""}, event_id=self.first.content_id)["event"]
        self.assertIsNone(cleared["cohort"])
        self.assertFalse(cleared["qna_shared"])

    def test_unknown_cohort_is_a_400_and_rolls_back(self) -> None:
        from events.admin_services import EventAdminError, update_event

        with self.assertRaises(EventAdminError) as caught:
            update_event(
                {"title": "Renamed", "cohort": "de-zoomcamp/1999"}, event_id=self.first.content_id
            )
        self.assertEqual(caught.exception.code, "unknown_cohort")
        self.assertEqual(caught.exception.status, 400)
        self.assertFalse(EventCohort.objects.exists())

    def test_hosting_without_a_cohort_is_refused(self) -> None:
        from events.admin_services import EventAdminError, update_event

        with self.assertRaises(EventAdminError):
            update_event({"cohort_qna_host": True}, event_id=self.first.content_id)
