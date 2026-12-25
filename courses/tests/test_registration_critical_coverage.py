"""Course registration: the attribution question and the campaign source, path by path.

"How did you hear about this course?" (``heard_from`` / ``heard_from_other``)
is optional.  ``test_registration_flow.RegistrationHeardFromTests`` pins the
new visitor's onboarding link and one signed-in choice; this module pins the
paths it leaves out: the member's one-click and full forms left unanswered,
"Other" with and without its text, a value outside the choices, the text
limit, the pending-registration link (answered, unanswered, a row written
before the question existed, a replaced answer, a replayed link), the
recovery command, an address that already has an account, the member sent
through the questionnaire, and the old anonymous form with its own link.

The registration flow keeps no UTM parameter, HTTP referrer or landing page.
The only campaign attribution a registration carries is the cross-sell link
source (``?src=``, kept in the session) and the personal invite
(``?ref=``, ``test_invite_links``); the last class pins the source through
the email round trip and that ``utm_*`` values are stored nowhere.
"""

from __future__ import annotations

import os
import tempfile
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlsplit

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import CourseRegistration
from courses.models.pending_registration import PendingCourseRegistration
from courses.services import cross_sell
from courses.services import registration_flow as flow
from courses.services.email_verification import EmailVerification
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from courses.tests.test_registration_flow import SLACK_PROFILE, RegistrationFlowBase
from onboarding.models import PendingIntent

UTM = {
    "utm_source": "newsletter",
    "utm_medium": "email",
    "utm_campaign": "launch-2027",
    "utm_content": "hero-button",
    "utm_term": "data engineering",
    "referrer": "https://referrer.example.com/post",
    "landing_page": "/courses/flow-zoomcamp",
}
UTM_QUERY = "utm_source=newsletter&utm_medium=email&utm_campaign=launch-2027"


def attribution(registration: CourseRegistration) -> tuple[str, str]:
    return registration.heard_from, registration.heard_from_other


class MemberAttributionTests(RegistrationFlowBase):
    """A signed-in member's form: the one-click stand-in and the full form."""

    def register(self, account: User, **answers: str) -> CourseRegistration | None:
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.action, {"page": self.page, **answers})
        self.assertEqual(response.status_code, 302)
        return CourseRegistration.objects.filter(user=account).first()

    def test_one_click_without_an_answer_registers_with_blank_attribution(self) -> None:
        cases: tuple[dict[str, str], ...] = ({}, {"heard_from": "", "heard_from_other": ""})
        for index, answers in enumerate(cases):
            with self.subTest(answers=answers):
                account = self.member(f"blank{index}@example.com", newsletter_subscribed=True)
                row = self.register(account, **answers)
                assert row is not None
                self.assertTrue(row.email_confirmed)
                self.assertEqual(row.status, CourseRegistration.Status.APPROVED)
                self.assertEqual(attribution(row), ("", ""))
        # Blank, never NULL and never a made-up default choice.
        self.assertEqual(
            CourseRegistration.objects.filter(heard_from="", heard_from_other="").count(), 2
        )

    def test_application_form_keeps_the_question_optional_and_saves_an_answer(self) -> None:
        self.make_application()
        cases: tuple[tuple[dict[str, str], tuple[str, str]], ...] = (
            ({}, ("", "")),
            ({"heard_from": "newsletter"}, ("newsletter", "")),
        )
        for index, (answers, expected) in enumerate(cases):
            with self.subTest(answers=answers):
                account = self.member(f"applicant{index}@example.com", newsletter_subscribed=True)
                row = self.register(
                    account,
                    experience="Five years of Python.",
                    motivation="Build agents.",
                    **answers,
                )
                assert row is not None
                self.assertEqual(row.status, CourseRegistration.Status.PENDING)
                self.assertEqual(row.motivation, "Build agents.")
                self.assertEqual(attribution(row), expected)

    def test_other_is_saved_with_its_exact_text_or_without_any(self) -> None:
        cases = (
            ("  Zoë's Slack #data-eng, 2nd thread  ", "Zoë's Slack #data-eng, 2nd thread"),
            ("", ""),
            ("   ", ""),
        )
        for index, (typed, stored) in enumerate(cases):
            with self.subTest(typed=typed):
                account = self.member(f"other{index}@example.com", newsletter_subscribed=True)
                row = self.register(account, heard_from="other", heard_from_other=typed)
                assert row is not None
                self.assertEqual(attribution(row), ("other", stored))

    def test_text_alone_without_a_choice_is_not_an_answer(self) -> None:
        account = self.member(newsletter_subscribed=True)
        row = self.register(account, heard_from_other="A study group")
        assert row is not None
        self.assertEqual(attribution(row), ("", ""))

    def test_a_value_outside_the_choices_is_refused_then_a_real_choice_registers(self) -> None:
        account = self.member(newsletter_subscribed=True)
        self.assertIsNone(self.register(account, heard_from="shortwave"))
        page = self.client.get(self.page).content.decode()
        self.assertIn("Select a valid choice. shortwave is not one of the available choices.", page)
        row = self.register(account, heard_from="linkedin")
        assert row is not None
        self.assertEqual(attribution(row), ("linkedin", ""))

    def test_text_over_the_limit_is_refused_not_truncated(self) -> None:
        account = self.member(newsletter_subscribed=True)
        self.assertIsNone(self.register(account, heard_from="other", heard_from_other="x" * 256))
        self.assertIn("at most 255 characters", self.client.get(self.page).content.decode())
        row = self.register(account, heard_from="other", heard_from_other="x" * 255)
        assert row is not None
        self.assertEqual(attribution(row), ("other", "x" * 255))

    def test_member_sent_through_the_questionnaire_keeps_the_answer(self) -> None:
        cases: tuple[tuple[dict[str, str], tuple[str, str]], ...] = (
            ({"heard_from": "friend"}, ("friend", "")),
            ({}, ("", "")),
        )
        for index, (answers, expected) in enumerate(cases):
            with self.subTest(answers=answers):
                account = self.member(
                    f"questionnaire{index}@example.com", answered=False, newsletter_subscribed=True
                )
                self.client.force_login(account)
                response = self.client.post(self.action, {"page": self.page, **answers})
                self.assertEqual(response["Location"], "/onboarding/course/")
                self.assertFalse(CourseRegistration.objects.filter(user=account).exists())
                with self.captureOnCommitCallbacks(execute=True):
                    self.client.post("/onboarding/course/", SLACK_PROFILE)
                row = CourseRegistration.objects.get(user=account)
                self.assertTrue(row.email_confirmed)
                self.assertEqual(attribution(row), expected)


class PendingRegistrationAttributionTests(RegistrationFlowBase):
    """``PendingCourseRegistration``: the answers wait in ``payload`` for the link."""

    def cleaned(self, **answers: str) -> dict[str, object]:
        return {
            "name": "Pending Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": True,
            **answers,
        }

    def start(self, email: str, **answers: str) -> PendingCourseRegistration:
        with self.captureOnCommitCallbacks(execute=True):
            return flow.start_pending_registration(
                self.campaign, email=email, cleaned_data=self.cleaned(**answers)
            )

    def pending_paths(self, email: str) -> list[str]:
        urls = EmailDelivery.objects.filter(
            template_key="course-registration-pending", recipient_email=email
        ).values_list("context_data__confirm_url", flat=True)
        return [url[url.index("/courses/") :] for url in urls]

    def test_the_link_carries_the_answer_into_the_registration_and_a_replay_keeps_it(self) -> None:
        pending = self.start(
            "pending@example.com", heard_from="other", heard_from_other="A meetup in Berlin"
        )
        self.assertEqual(pending.payload["heard_from"], "other")
        self.assertEqual(pending.payload["heard_from_other"], "A meetup in Berlin")
        self.assertFalse(CourseRegistration.objects.exists())
        path = self.confirm_path("pending@example.com")
        # The answers never ride in the link.
        self.assertNotIn("other", path.rsplit("/", 2)[-2])

        other_device = Client()
        self.assertContains(other_device.get(path), "Confirm and register")
        self.assertFalse(CourseRegistration.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(other_device.post(path).status_code, 302)
        row = CourseRegistration.objects.get()
        self.assertTrue(row.email_confirmed)
        self.assertEqual(attribution(row), ("other", "A meetup in Berlin"))
        pending.refresh_from_db()
        self.assertEqual(pending.registration, row)
        # The stored answers are personal data: gone once the row exists.
        self.assertEqual(pending.payload, {})

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(Client().post(path).status_code, 302)
        replayed = flow.complete_pending_registration(pending)
        self.assertFalse(replayed.created_registration)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        row.refresh_from_db()
        self.assertEqual(attribution(row), ("other", "A meetup in Berlin"))

    def test_an_unanswered_question_waits_as_blank_text_and_registers_blank(self) -> None:
        payload = flow.answers_payload(self.cleaned(heard_from="", heard_from_other=""))
        self.assertEqual((payload["heard_from"], payload["heard_from_other"]), ("", ""))
        # A form that never had the question leaves the keys out altogether.
        self.assertNotIn("heard_from", flow.answers_payload(self.cleaned()))

        self.start("unanswered@example.com", heard_from="", heard_from_other="")
        with self.captureOnCommitCallbacks(execute=True):
            response = Client().post(self.confirm_path("unanswered@example.com"))
        self.assertEqual(response.status_code, 302)
        row = CourseRegistration.objects.get()
        self.assertTrue(row.email_confirmed)
        self.assertEqual(attribution(row), ("", ""))

    def test_a_row_written_before_the_question_existed_still_completes(self) -> None:
        pending = PendingCourseRegistration(
            campaign=self.campaign, email="old@example.com", email_normalized="old@example.com"
        )
        pending.payload = {"name": "Old Person", "accepted_newsletter": False}
        flow._issue_pending_token(pending, timezone.now())
        pending.save()
        with self.captureOnCommitCallbacks(execute=True):
            completion = flow.complete_pending_registration(pending)
        self.assertTrue(completion.created_registration)
        self.assertEqual(attribution(completion.registration), ("", ""))

    def test_a_second_submit_replaces_the_waiting_answer(self) -> None:
        first = self.start("again@example.com", heard_from="youtube")
        second = self.start("again@example.com", heard_from="", heard_from_other="")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.payload["heard_from"], "")
        paths = {
            flow._token_hash(path.rstrip("/").rsplit("/", 1)[-1]): path
            for path in self.pending_paths("again@example.com")
        }
        self.assertEqual(len(paths), 2)
        stale_path = next(path for digest, path in paths.items() if digest != second.token_hash)
        # The first link stopped working when the second was issued.
        self.assertEqual(Client().post(stale_path).status_code, 404)
        self.assertFalse(CourseRegistration.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(Client().post(paths[second.token_hash]).status_code, 302)
        # The latest submit wins, an earlier answer is not resurrected.
        self.assertEqual(attribution(CourseRegistration.objects.get()), ("", ""))

    def test_an_address_confirmed_before_registers_at_once_with_the_answer(self) -> None:
        account = self.member("known@example.com", newsletter_subscribed=False)
        EmailVerification.objects.create(
            email_normalized="known@example.com", confirmed_at=timezone.now()
        )
        pending = self.start("known@example.com", heard_from="google")
        self.assertIsNotNone(pending.completed_at)
        row = CourseRegistration.objects.get()
        self.assertEqual(row.user, account)
        self.assertEqual(attribution(row), ("google", ""))
        self.assertEqual(pending.payload, {})

    def test_the_recovery_command_keeps_the_answer(self) -> None:
        tokens = []
        for email, answers in (
            ("answered@example.com", {"heard_from": "podcast", "heard_from_other": ""}),
            ("silent@example.com", {}),
        ):
            pending = PendingCourseRegistration(
                campaign=self.campaign, email=email, email_normalized=email
            )
            pending.payload = {"name": "Some Person", "accepted_newsletter": False, **answers}
            tokens.append(flow._issue_pending_token(pending, timezone.now()))
            pending.save()
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as handle:
            handle.write("\n".join(tokens) + "\n")
        self.addCleanup(os.unlink, handle.name)
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command(
                "recover_failed_registrations", "--apply", tokens_file=handle.name, stdout=out
            )
        self.assertIn("completed=2", out.getvalue())
        answered = CourseRegistration.objects.get(email_normalized="answered@example.com")
        silent = CourseRegistration.objects.get(email_normalized="silent@example.com")
        self.assertEqual(attribution(answered), ("podcast", ""))
        self.assertEqual(attribution(silent), ("", ""))


class ExistingAccountAttributionTests(RegistrationFlowBase):
    """A signed-out form for an address that already has an account."""

    def test_the_link_attaches_the_registration_and_its_answer_to_the_account(self) -> None:
        cases: tuple[tuple[dict[str, str], tuple[str, str]], ...] = (
            ({"heard_from": "x"}, ("x", "")),
            ({}, ("", "")),
        )
        for index, (answers, expected) in enumerate(cases):
            with self.subTest(answers=answers):
                email = f"known{index}@example.com"
                account = self.member(email, newsletter_subscribed=False)
                EmailAddress.objects.filter(user=account).update(verified=False)
                path = self.visitor_signup(
                    Client(), self.new_visitor_payload(email=email, **answers)
                )
                self.assertFalse(CourseRegistration.objects.filter(user=account).exists())
                browser = Client()
                with self.captureOnCommitCallbacks(execute=True):
                    browser.post(path)
                row = CourseRegistration.objects.get(user=account)
                self.assertTrue(row.email_confirmed)
                self.assertEqual(attribution(row), expected)
                self.assertNotIn("_auth_user_id", browser.session)


class LegacyAnonymousAttributionTests(RegistrationCampaignBase):
    """The revert lever's anonymous form: the row is written before the link."""

    def test_answer_or_none_is_saved_at_submit_and_survives_the_confirm_link(self) -> None:
        cases: tuple[tuple[dict[str, str], tuple[str, str]], ...] = (
            ({}, ("", "")),
            ({"heard_from": "google", "heard_from_other": "Do not save"}, ("google", "")),
            (
                {"heard_from": "other", "heard_from_other": " A colleague's talk "},
                (
                    "other",
                    "A colleague's talk",
                ),
            ),
        )
        for index, (answers, expected) in enumerate(cases):
            with self.subTest(answers=answers):
                email = f"anon{index}@example.com"
                with self.captureOnCommitCallbacks(execute=True):
                    response = Client().post(
                        self.campaign_url(), {**self.registration_payload(email=email), **answers}
                    )
                self.assertEqual(response.status_code, 200)
                row = CourseRegistration.objects.get(email_normalized=email)
                self.assertFalse(row.email_confirmed)
                self.assertEqual(attribution(row), expected)
                confirm = reverse(
                    "registration_confirm", kwargs={"token": row.email_confirmation_token}
                )
                self.assertContains(Client().get(confirm), "Your email is confirmed")
                row.refresh_from_db()
                self.assertTrue(row.email_confirmed)
                self.assertEqual(attribution(row), expected)

    def test_a_value_outside_the_choices_saves_no_row(self) -> None:
        response = self.client.post(
            self.campaign_url(), {**self.registration_payload(), "heard_from": "shortwave"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertContains(response, "Select a valid choice.")


class CampaignSourceAndUtmTests(RegistrationFlowBase):
    """What a visit's query string leaves on the registration."""

    def test_cross_sell_source_and_answer_survive_the_link_on_another_device(self) -> None:
        browser = Client()
        with patch("courses.services.cross_sell.record_event"):
            browser.get(f"{self.action}?src=xsell&from=other-zoomcamp")
        self.assertEqual(
            browser.session[cross_sell.SESSION_SOURCE_KEY],
            {str(self.campaign.pk): cross_sell.SOURCE_LINK},
        )
        path = self.visitor_signup(browser, self.new_visitor_payload(heard_from="newsletter"))
        intent = PendingIntent.objects.get(email_normalized="new.person@example.com")
        self.assertEqual(intent.context["source"], cross_sell.SOURCE_LINK)
        self.assertEqual(intent.answers["heard_from"], "newsletter")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(Client().post(path).status_code, 302)
        row = CourseRegistration.objects.get()
        self.assertEqual(row.source, cross_sell.SOURCE_LINK)
        self.assertEqual(attribution(row), ("newsletter", ""))
        self.assertIsNone(row.referred_by_id)

    def test_utm_and_referrer_values_are_accepted_and_stored_nowhere(self) -> None:
        columns = {field.name for field in CourseRegistration._meta.get_fields()}
        self.assertFalse({name for name in columns if "utm" in name or "landing" in name})
        self.assertFalse(set(UTM) & set(flow.PAYLOAD_KEYS))

        # A member: the tagged visit, then the form posted to the tagged action.
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)
        self.assertEqual(self.client.get(f"{self.page}?{UTM_QUERY}").status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{self.action}?{UTM_QUERY}",
                {"page": self.page, **UTM},
                HTTP_REFERER="https://referrer.example.com/post",
            )
        self.assertEqual(response.status_code, 302)
        member_row = CourseRegistration.objects.get(user=account)
        self.assertEqual((member_row.source, member_row.heard_from), ("", ""))
        self.assertNotIn(cross_sell.SESSION_SOURCE_KEY, self.client.session)

        # A new visitor: nothing of it waits with the answers or the context.
        browser = Client()
        browser.get(f"{self.page}?{UTM_QUERY}", HTTP_REFERER="https://referrer.example.com/post")
        response = browser.post(f"{self.action}?{UTM_QUERY}", {**self.new_visitor_payload(), **UTM})
        self.assertEqual(response["Location"], "/onboarding/course/")
        browser.post("/onboarding/course/", {"email": "new.person@example.com", **SLACK_PROFILE})
        intent = PendingIntent.objects.get(email_normalized="new.person@example.com")
        self.assertEqual(intent.context, {"campaign": self.campaign.slug})
        waiting = f"{intent.answers} {intent.context}"
        for value in ("utm_", "launch-2027", "hero-button", "referrer.example.com"):
            self.assertNotIn(value, waiting)
        delivery = EmailDelivery.objects.get(
            template_key="onboarding-verify", recipient_email=intent.email_normalized
        )
        path = urlsplit(delivery.context_data["confirm_url"]).path
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(Client().post(path).status_code, 302)
        visitor_row = CourseRegistration.objects.get(email_normalized="new.person@example.com")
        self.assertEqual((visitor_row.source, visitor_row.heard_from), ("", ""))
        self.assertIsNone(visitor_row.referred_by_id)

    def test_an_unknown_or_oversized_src_leaves_the_source_blank(self) -> None:
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)
        for src in ("evil", "xsell-link", "x" * 5000, "xsell%00"):
            self.assertEqual(self.client.get(f"{self.action}?src={src}").status_code, 301)
        self.assertNotIn(cross_sell.SESSION_SOURCE_KEY, self.client.session)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page})
        self.assertEqual(CourseRegistration.objects.get(user=account).source, "")
