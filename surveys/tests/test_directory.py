"""The public /surveys/ directory and the results gate (pending vs published)."""

import uuid

from django.test import TestCase
from django.urls import reverse

from surveys.models import COMMUNITY_SERIES, Survey, SurveyResponse, SurveyVersion

DEFINITION = {
    "questions": [
        {
            "id": "role",
            "type": "single",
            "prompt": "Synthetic role?",
            "options": [{"value": "ds", "label": "Synthetic DS"}],
        }
    ]
}


def make_survey(slug, *, status, series=COMMUNITY_SERIES, edition="", public=False, version=True):
    survey = Survey.objects.create(
        slug=slug,
        title=f"Synthetic {slug}",
        status=status,
        series=series,
        edition=edition,
        results_public=public,
    )
    if version:
        SurveyVersion.objects.create(survey=survey, number=1, definition=DEFINITION)
    return survey


def answer(survey, count):
    version = survey.live_version
    for _ in range(count):
        SurveyResponse.objects.create(
            version=version, submission_token=uuid.uuid4(), answers={"role": "ds"}
        )


class DirectoryTests(TestCase):
    def setUp(self):
        self.current = make_survey("community-survey-2099", status="open", edition="2099")
        self.archive = make_survey(
            "community-survey-2097-2098", status="closed", edition="2097-2098", public=True
        )
        self.pending = make_survey(
            "community-survey-2098-2099", status="closed", edition="2098-2099"
        )
        make_survey("community-survey-2100", status="draft", edition="2100")
        make_survey("community-survey-unpublished", status="open", edition="2101", version=False)
        make_survey("private-form", status="open", series="")
        make_survey("other-series", status="closed", series="partner-poll", public=True)

    def test_root_is_a_page_not_a_redirect(self):
        page = self.client.get("/surveys")
        self.assertEqual(page.status_code, 200)
        self.assertTemplateUsed(page, "surveys/directory.html")

    def test_lists_only_published_community_editions_newest_first(self):
        page = self.client.get(reverse("surveys:directory"))
        slugs = [row["survey"].slug for row in page.context["editions"]]
        self.assertEqual(
            slugs,
            ["community-survey-2099", "community-survey-2098-2099", "community-survey-2097-2098"],
        )
        for hidden in ("2100", "unpublished", "private-form", "other-series"):
            self.assertNotContains(page, hidden)

    def test_actions_follow_each_edition_state(self):
        page = self.client.get(reverse("surveys:directory"))
        take = reverse("surveys:take", args=[self.current.slug])
        self.assertContains(page, f'href="{take}"')
        self.assertContains(page, "Take the survey", count=1)
        archive_results = reverse("surveys:results", args=[self.archive.slug])
        self.assertContains(page, f'href="{archive_results}"')
        self.assertContains(page, "View results", count=1)
        # The open and the closed-unprocessed editions link their results address.
        for survey in (self.current, self.pending):
            results = reverse("surveys:results", args=[survey.slug])
            # A full-size touch target: the shared compact secondary button.
            self.assertRegex(
                page.content.decode(),
                r'<a\s+class="cta cta-secondary cta-compact[^"]*"[^>]*'
                rf'\shref="{results}"[^>]*>\s*Results pending\s*</a>',
            )
        self.assertContains(page, "Results pending", count=2)
        # The open row leads with the page's one primary: first in Tab order.
        html = page.content.decode()
        self.assertLess(html.index("Take the survey"), html.index("Results pending"))

    def test_shows_no_counts(self):
        answer(self.archive, 7)
        page = self.client.get(reverse("surveys:directory"))
        self.assertNotContains(page, "7 responses")
        self.assertNotContains(page, "Synthetic DS")

    def test_a_new_edition_is_listed_without_code_changes(self):
        make_survey("community-survey-2102", status="open", edition="2102")
        page = self.client.get(reverse("surveys:directory"))
        self.assertEqual(page.context["editions"][0]["survey"].slug, "community-survey-2102")

    def test_empty_directory_says_so(self):
        Survey.objects.filter(series=COMMUNITY_SERIES).update(status="draft")
        self.assertContains(self.client.get("/surveys"), "No survey is published yet.")

    def test_trailing_slash_addresses_redirect_permanently(self):
        response = self.client.get("/surveys/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/surveys")
        response = self.client.get("/surveys/community-survey-2099/results/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/surveys/community-survey-2099/results")

    def test_deep_legacy_survey_redirects_are_kept(self):
        for path in ("/surveys/2025-2026/ml-mlops", "/surveys/2025-2026/ai-engineering"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 301)
            self.assertEqual(response["Location"], "/courses")


class ResultsGateTests(TestCase):
    def results(self, slug):
        return self.client.get(reverse("surveys:results", args=[slug]))

    def test_open_edition_has_an_honest_pending_page(self):
        survey = make_survey("community-survey-2099", status="open", edition="2099")
        answer(survey, 6)
        page = self.results(survey.slug)
        self.assertEqual(page.status_code, 200)
        self.assertTemplateUsed(page, "surveys/results_pending.html")
        self.assertContains(page, "after it closes")
        self.assertContains(page, reverse("surveys:take", args=[survey.slug]))
        self.assertContains(page, '<meta name="robots" content="noindex">', html=True)
        self.assertNotContains(page, "6 responses")
        self.assertNotContains(page, "answered")
        self.assertNotContains(page, "Synthetic DS")

    def test_open_edition_stays_pending_even_if_flagged_public(self):
        survey = make_survey("community-survey-2099", status="open", public=True)
        answer(survey, 6)
        page = self.results(survey.slug)
        self.assertTemplateUsed(page, "surveys/results_pending.html")
        self.assertNotContains(page, "Synthetic DS")

    def test_closed_unpublished_edition_is_pending_and_unchanged(self):
        survey = make_survey("community-survey-2098", status="closed")
        answer(survey, 6)
        page = self.results(survey.slug)
        self.assertTemplateUsed(page, "surveys/results_pending.html")
        self.assertContains(page, "once the responses are processed")
        self.assertNotContains(page, "Take the survey")
        survey.refresh_from_db()
        self.assertFalse(survey.results_public)
        self.assertEqual(SurveyResponse.objects.count(), 6)

    def test_closed_public_edition_uses_the_aggregate_page(self):
        survey = make_survey("community-survey-2097", status="closed", public=True)
        answer(survey, 6)
        page = self.results(survey.slug)
        self.assertTemplateUsed(page, "surveys/results.html")
        self.assertContains(page, "6 responses")
        self.assertContains(page, "Synthetic DS: 6")

    def test_pending_switches_to_results_without_a_stale_cache(self):
        # Publishing results flips the same address from pending to aggregate, so
        # neither the directory nor the results address may be cached at the edge.
        survey = make_survey("community-survey-2098", status="closed")
        for page in (self.client.get(reverse("surveys:directory")), self.results(survey.slug)):
            self.assertIn("no-store", page["Cache-Control"])
            self.assertNotIn("public", page["Cache-Control"])
        Survey.objects.filter(pk=survey.pk).update(results_public=True)
        self.assertTemplateUsed(self.results(survey.slug), "surveys/results.html")

    def test_drafts_and_other_surveys_have_no_results_page(self):
        make_survey("community-survey-draft", status="draft")
        make_survey("community-survey-empty", status="open", version=False)
        make_survey("private-form", status="open", series="")
        make_survey("private-closed", status="closed", series="")
        for slug in (
            "community-survey-draft",
            "community-survey-empty",
            "private-form",
            "private-closed",
            "missing",
        ):
            with self.subTest(slug=slug):
                self.assertEqual(self.results(slug).status_code, 404)
