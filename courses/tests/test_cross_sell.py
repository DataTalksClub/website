"""Cross-sell after registration (_docs/runbooks/cross-sell.md)."""

import datetime
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from courses.course_state import course_date
from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.registration_confirmation import confirm_registration_by_token
from courses.services import cross_sell
from courses.tests.registration_campaign_base import RegistrationCampaignBase


class CrossSellBase(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        self.de = self.make_campaign(
            "de-zoomcamp", "Data Engineering Zoomcamp", today + datetime.timedelta(days=60)
        )
        self.ml = self.make_campaign(
            "ml-zoomcamp", "ML Zoomcamp", today + datetime.timedelta(days=30)
        )
        self.mlops = self.make_campaign(
            "mlops-zoomcamp", "MLOps Zoomcamp", today + datetime.timedelta(days=90)
        )
        self.nodate = self.make_campaign("ai-dev-tools", "AI Dev Tools", None)

    def make_campaign(self, slug, title, start_date, **campaign_fields):
        cohort = Cohort.objects.create(
            slug=f"{slug}-2026",
            title=f"{title} 2026",
            description=f"{title} course",
            start_date=start_date,
        )
        return RegistrationCampaign.objects.create(
            slug=slug,
            title=title,
            current_course=cohort,
            **campaign_fields,
        )

    def slugs(self, items):
        return [item.campaign.slug for item in items]

    def register(self, **extra):
        payload = self.registration_payload()
        payload.update(extra)
        return self.client.post(self.campaign_url(), payload)


class SuggestionRuleTests(CrossSellBase):
    def test_fallback_orders_by_start_date_with_undated_last(self):
        items = cross_sell.suggestions(self.campaign, limit=10)
        self.assertEqual(
            self.slugs(items),
            ["ml-zoomcamp", "de-zoomcamp", "mlops-zoomcamp", "ai-dev-tools"],
        )

    def test_default_limit_is_three(self):
        self.assertEqual(len(cross_sell.suggestions(self.campaign)), 3)

    def test_curated_campaigns_come_first(self):
        self.campaign.suggested_campaigns.set([self.mlops, self.nodate])
        items = cross_sell.suggestions(self.campaign)
        self.assertEqual(self.slugs(items), ["mlops-zoomcamp", "ai-dev-tools", "ml-zoomcamp"])

    def test_curation_is_not_symmetric(self):
        self.campaign.suggested_campaigns.set([self.mlops])
        self.assertFalse(self.mlops.suggested_campaigns.exists())

    def test_excludes_finished_inactive_hidden_and_flagged(self):
        Cohort.objects.filter(pk=self.ml.current_course_id).update(finished=True)
        RegistrationCampaign.objects.filter(pk=self.de.pk).update(is_active=False)
        RegistrationCampaign.objects.filter(pk=self.nodate.pk).update(exclude_from_suggestions=True)
        hidden = self.make_campaign("hidden", "Hidden", None)
        Cohort.objects.filter(pk=hidden.current_course_id).update(visible=False)
        items = cross_sell.suggestions(self.campaign, limit=10)
        self.assertEqual(self.slugs(items), ["mlops-zoomcamp"])

    @override_settings(CROSS_SELL_EXCLUDED_CAMPAIGNS=["ml-zoomcamp"])
    def test_settings_exclusion_list(self):
        self.assertNotIn("ml-zoomcamp", self.slugs(cross_sell.suggestions(self.campaign, limit=10)))

    def test_excludes_same_course_family(self):
        sibling = RegistrationCampaign.objects.create(
            slug="llm-next",
            title="LLM next",
            current_course=Cohort.objects.create(
                slug="llm-zoomcamp-2027",
                title="LLM Zoomcamp 2027",
                identifier="2027",
                year=2027,
                course=self.course.course,
            ),
        )
        self.assertNotIn(sibling.slug, self.slugs(cross_sell.suggestions(self.campaign, limit=10)))

    def test_excludes_already_registered_and_enrolled(self):
        user = self.create_signed_user()
        CourseRegistration.objects.create(
            campaign=self.ml,
            email="SIGNED@example.com",
            name="Signed",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.OTHER,
        )
        Enrollment.objects.create(student=user, course=self.de.current_course)
        items = cross_sell.suggestions(self.campaign, user=user, limit=10)
        self.assertEqual(self.slugs(items), ["mlops-zoomcamp", "ai-dev-tools"])

    def test_application_campaigns_are_link_only(self):
        RegistrationCampaign.objects.filter(pk=self.ml.pk).update(requires_approval=True)
        items = {item.campaign.slug: item for item in cross_sell.suggestions(self.campaign)}
        self.assertFalse(items["ml-zoomcamp"].one_click)
        self.assertTrue(items["de-zoomcamp"].one_click)
        self.assertEqual(
            items["ml-zoomcamp"].url, "/courses/register/ml-zoomcamp/?src=xsell&from=llm-zoomcamp"
        )


class SuccessPageTests(CrossSellBase):
    """The registered state lists other open courses as links, nothing more."""

    def test_success_page_lists_dated_open_courses_as_links_and_records_impression(self):
        with patch("courses.services.cross_sell.record_event") as event:
            response = self.register()
        self.assertContains(response, "Also open for registration:")
        self.assertContains(
            response, 'href="/courses/register/ml-zoomcamp/?src=xsell&amp;from=llm-zoomcamp"'
        )
        # Undated "next cohort" rows, checkboxes and bulk buttons are gone.
        self.assertNotContains(response, "AI Dev Tools")
        self.assertNotContains(response, "Register for selected")
        self.assertNotContains(response, 'name="campaigns"')
        self.assertNotContains(response, "What to do next")
        names = [call.args[0] for call in event.call_args_list]
        self.assertIn("cross_sell.impression", names)

    def test_success_page_writes_start_dates_in_the_course_date_form(self):
        """The done screen writes dates the way the course pages do ("Mon 18 Jan 2027")."""
        own_start = timezone.localdate() + datetime.timedelta(days=45)
        Cohort.objects.filter(pk=self.course.pk).update(start_date=own_start)

        self.register()
        CourseRegistration.objects.filter(campaign=self.campaign).update(email_confirmed=True)
        response = self.client.get(self.campaign_url())

        self.assertContains(response, f"The course starts on {course_date(own_start)}.")
        self.assertContains(response, f"(starts {course_date(self.ml.current_course.start_date)})")

    def test_application_courses_are_not_listed(self):
        RegistrationCampaign.objects.filter(pk=self.ml.pk).update(requires_approval=True)
        response = self.register()
        self.assertNotContains(response, ">ML Zoomcamp<")

    def test_form_page_before_registration_has_no_suggestions(self):
        response = self.client.get(self.campaign_url())
        self.assertNotContains(response, "Also open for registration")

    def test_the_one_click_endpoint_is_gone(self):
        response = self.client.post(f"{self.campaign_url()}also/", {"campaign": "ml-zoomcamp"})
        self.assertIn(response.status_code, {404, 405})
        self.assertFalse(CourseRegistration.objects.exists())


class ConfirmationTests(CrossSellBase):
    """One-click copies made by the old panel still follow their source."""

    def _historic_copies(self, *, confirmed=False):
        self.register()
        source = CourseRegistration.objects.get(campaign=self.campaign)
        for campaign in (self.ml, self.de):
            CourseRegistration.objects.create(
                campaign=campaign,
                email=source.email,
                name=source.name,
                source="xsell",
                referred_by=source,
                accepted_newsletter=True,
                email_confirmed=confirmed,
            )
        return source

    def test_source_confirmation_confirms_one_click_copies(self):
        source = self._historic_copies()
        registration, outcome = confirm_registration_by_token(
            CourseRegistration, source.email_confirmation_token
        )
        self.assertEqual(outcome, "confirmed")
        self.assertEqual(
            CourseRegistration.objects.filter(source="xsell", email_confirmed=True).count(), 2
        )

    def test_email_fix_moves_unconfirmed_copies(self):
        source = self._historic_copies()
        source.email = "fixed@example.com"
        source.save(update_fields=["email", "email_normalized"])
        cross_sell.follow_email_fix(source)
        self.assertEqual(
            set(
                CourseRegistration.objects.filter(source="xsell").values_list(
                    "email_normalized", flat=True
                )
            ),
            {"fixed@example.com"},
        )

    def test_deleting_source_removes_unconfirmed_copies(self):
        source = self._historic_copies()
        source.delete()
        self.assertFalse(CourseRegistration.objects.filter(source="xsell").exists())


class TrackingTests(CrossSellBase):
    def test_link_click_is_recorded_and_kept_as_source(self):
        ml_url = reverse("registration_campaign", kwargs={"campaign_slug": "ml-zoomcamp"})
        with patch("courses.services.cross_sell.record_event") as event:
            self.client.get(f"{ml_url}?src=xsell-email&from=llm-zoomcamp")
        self.assertEqual(event.call_args.args[0], "cross_sell.click")
        self.assertEqual(event.call_args.kwargs["properties"]["source"], "xsell-email")
        self.client.post(ml_url, self.registration_payload())
        self.assertEqual(CourseRegistration.objects.get(campaign=self.ml).source, "xsell-email")

    def test_plain_visit_has_no_source(self):
        self.register()
        self.assertEqual(CourseRegistration.objects.get(campaign=self.campaign).source, "")

    def test_unknown_src_is_ignored(self):
        with patch("courses.services.cross_sell.record_event") as event:
            self.client.get(f"{self.campaign_url()}?src=evil")
        event.assert_not_called()


class EmailTests(CrossSellBase):
    def test_email_block_lists_suggestions_with_tracking_links(self):
        self.register()
        source = CourseRegistration.objects.get(campaign=self.campaign)
        text = cross_sell.email_suggestions_markdown(source)
        self.assertIn("You might also like", text)
        self.assertNotIn("**", text)  # mail bodies carry no bold (owner, 2026-12-11)
        self.assertIn("[ML Zoomcamp](", text)
        self.assertIn("/courses/register/ml-zoomcamp/?src=xsell-email&from=llm-zoomcamp", text)
        self.assertIn("(starts ", text)

    def test_email_block_empty_without_candidates(self):
        RegistrationCampaign.objects.exclude(pk=self.campaign.pk).update(is_active=False)
        self.register()
        source = CourseRegistration.objects.get(campaign=self.campaign)
        self.assertEqual(cross_sell.email_suggestions_markdown(source), "")
