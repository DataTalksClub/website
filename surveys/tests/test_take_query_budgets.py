"""Survey take query budgets: anon GET <=1 SQL, POST coalesced writes (intake 98520ed0).

Production (11:00 Berlin / 10:00 UTC VictoriaLogs) logged anon
``GET /surveys/<slug>/`` at 2.5 SQL / 0.3 cache / 258 ms CPU and user
``POST /surveys/<slug>/`` at 7.0 primary statements.  The take payload
(survey row + frozen version definition) is immutable while cached --
versions are append-only and publish()/close()/reopen() invalidate the key --
so a warm GET reads no survey table, and the submit stores the owner in the
response INSERT itself instead of SELECT-then-INSERT-then-UPDATE.

The harness counts statements the way
``courses.tests.test_registration_primary_statements`` does: autocommit as in
production, the read-replica router recording where each statement would go.
SQLite shows the transaction's ``BEGIN`` explicitly (PostgreSQL opens it
implicitly) and the control statements (SAVEPOINT/RELEASE/COMMIT) are filtered
when the budget names data statements; production counts the same data
statements.  The test environment configures no social login providers, so the
providers lookup (cached in production) still runs here and is excluded from
the surveys-owned assertions, which are the regression guard.
"""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TransactionTestCase
from django.urls import reverse

from accounts.tests.test_signin_phases import routed_statements
from surveys import services
from surveys.models import Survey, SurveyResponse
from test_support.cache_calls import count_cache_calls

DEFINITION = {
    "intro": "Budget intro.",
    "thanks": "Budget thanks.",
    "questions": [
        {
            "id": "role",
            "type": "single",
            "prompt": "Role?",
            "required": True,
            "options": [{"value": "ds", "label": "DS"}, {"value": "other", "label": "Other"}],
        },
        {"id": "note", "type": "text", "prompt": "Note?"},
    ],
}

#: Control statements the harness sees on SQLite (and PostgreSQL emits as
#: protocol messages): not data reads or writes, excluded from data budgets.
_CONTROL_PREFIXES = ("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK")


def _data(statements: list[tuple[str, str]]) -> list[str]:
    return [sql for _, sql in statements if not sql.strip().upper().startswith(_CONTROL_PREFIXES)]


def _steady(statements: list[str]) -> list[str]:
    """Exclude settings/config reads that go cold under ``override_settings``.

    Same cut ``onboarding.tests.test_primary_statements`` makes: entering
    ``routed_statements`` overrides settings, which drops the in-process config
    memo, so the measured request re-reads the (production-warm) runtime
    config.  Those rows belong to core, never to surveys.
    """

    return [
        sql
        for sql in statements
        if '"cb_config_setting"' not in sql
        and '"core_operationalsetting"' not in sql
        and '"core_mailtemplatepublication"' not in sql
    ]


def _surveys(statements: list[str]) -> list[str]:
    return [sql for sql in statements if "surveys_" in sql]


def _measured(statements: list[tuple[str, str]]) -> list[str]:
    """Data statements minus the settings/config reads that go cold in-harness."""
    return _steady(_data(statements))


class TakeQueryBudgetTests(TransactionTestCase):
    def setUp(self) -> None:
        cache.clear()
        self.survey = services.create_survey(slug="budget-survey", title="Budget survey")
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["budget-survey"])

    def _routed_get(self, client: Client):
        with routed_statements() as routed:
            response = client.get(self.url)
        return response, routed

    def _routed_post(self, client: Client, data: dict):
        with routed_statements() as routed:
            response = client.post(self.url, data)
        return response, routed

    def test_anon_get_warm_reads_no_survey_table(self) -> None:
        client = Client()
        first = client.get(self.url)
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, "Budget intro.")

        with count_cache_calls() as calls:
            response, routed = self._routed_get(Client())
        self.assertEqual(response.status_code, 200)
        measured = _measured(routed.statements)
        # The only statement left is the providers lookup: the test settings
        # configure no social apps, so it is never cached here (in production
        # it is cached for an hour).  The survey + version payload is cached.
        self.assertLessEqual(len(measured), 1, routed.describe())
        self.assertEqual(_surveys(measured), [], routed.describe())
        # A warm anonymous page is cache reads only: the definition payload and
        # the prebuilt questions, plus the (empty) providers lookup.
        self.assertLessEqual(calls.total, 4, repr(calls))
        self.assertFalse([call for call in calls.calls if call.endswith(".set")], repr(calls))

    def test_anon_get_keeps_per_request_values_out_of_the_cache(self) -> None:
        first = Client().get(self.url)
        second = Client().get(self.url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "Budget intro.")

        def token(page) -> str:
            return page.context["token"]

        # The submission token and the signed version marker differ per render:
        # the shared cache holds only the definition-derived rows, never CSRF
        # material or viewer state.
        self.assertNotEqual(token(first), token(second))
        self.assertNotEqual(first.context["version_marker"], second.context["version_marker"])

    def test_user_get_warm_reads_no_survey_table(self) -> None:
        user = get_user_model().objects.create_user(username="budget-member")
        client = Client()
        client.force_login(user)
        first = client.get(self.url)
        self.assertEqual(first.status_code, 200)

        response, routed = self._routed_get(client)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_surveys(_data(routed.statements)), [], routed.describe())

    def test_publish_invalidates_the_cached_payload(self) -> None:
        client = Client()
        self.assertContains(client.get(self.url), "Budget intro.")
        expanded = {
            **DEFINITION,
            "intro": "Second edition intro.",
            "questions": [
                *DEFINITION["questions"],
                {"id": "extra", "type": "text", "prompt": "Extra?"},
            ],
        }
        services.save_draft(self.survey, expanded)
        services.publish(self.survey)
        # A stale definition would still say the first intro and offer no
        # "extra" question; the publish must have dropped the cached payload.
        republished = client.get(self.url)
        self.assertContains(republished, "Second edition intro.")
        self.assertContains(republished, "Extra?")

    def test_close_invalidates_the_cached_payload(self) -> None:
        client = Client()
        self.assertContains(client.get(self.url), "Budget intro.")
        services.close(Survey.objects.get(slug="budget-survey"))
        closed = client.get(self.url)
        self.assertContains(closed, "closed")

    def test_user_post_coalesces_to_one_insert(self) -> None:
        user = get_user_model().objects.create_user(username="budget-poster")
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get(self.url).status_code, 200)

        response, routed = self._routed_post(
            client, {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(response.status_code, 200)
        measured = _measured(routed.statements)
        surveys = _surveys(measured)
        # Was: survey SELECT + version SELECT + response SELECT + response
        # INSERT + response UPDATE(user) = 5 surveys statements (7 with the
        # session/user reads).  Now: the cached payload needs no lookup and the
        # owner travels in the INSERT, so the only surveys statement is it.
        inserts = [sql for sql in surveys if sql.startswith("INSERT")]
        self.assertEqual(len(inserts), 1, routed.describe())
        self.assertEqual(
            [sql for sql in surveys if sql.startswith(("SELECT", "UPDATE"))],
            [],
            routed.describe(),
        )
        self.assertLessEqual(len(measured), 3, routed.describe())
        stored = SurveyResponse.objects.get()
        self.assertEqual(stored.user_id, user.pk)
        self.assertEqual(stored.answers, {"role": "ds"})

    def test_anon_post_coalesces_to_response_insert_plus_session(self) -> None:
        warm = Client()
        self.assertEqual(warm.get(self.url).status_code, 200)

        response, routed = self._routed_post(
            Client(), {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(response.status_code, 200)
        measured = _measured(routed.statements)
        surveys = _surveys(measured)
        inserts = [sql for sql in surveys if sql.startswith("INSERT")]
        self.assertEqual(len(inserts), 1, routed.describe())
        self.assertEqual(
            [sql for sql in surveys if sql.startswith(("SELECT", "UPDATE"))],
            [],
            routed.describe(),
        )
        # The response INSERT plus the guest-continuation session write; no
        # survey/version lookup on a warm cache.
        self.assertLessEqual(len(measured), 2, routed.describe())

    def test_double_submit_still_returns_the_first_row(self) -> None:
        client = Client()
        token = str(uuid.uuid4())
        first = client.post(self.url, {"q_role": "ds", "submission_token": token})
        self.assertEqual(first.status_code, 200)
        second = client.post(self.url, {"q_role": "other", "submission_token": token})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(SurveyResponse.objects.count(), 1)
        self.assertEqual(SurveyResponse.objects.get().answers, {"role": "ds"})

    def _enable_submit_first(self) -> None:
        survey = Survey.objects.get(slug="budget-survey")
        survey.account_after_submit = True
        survey.save(update_fields=["account_after_submit"])
        # The Survey post_save signal retires the cached take payload, so
        # the next GET serves the submit-first page from a fresh cache miss.

    def test_user_post_submit_first_coalesces_to_one_insert(self) -> None:
        """The live production path: community-survey-2026 is submit-first.

        The owner travels in the response INSERT itself and the row -- not
        the session -- proves ownership, so a signed-in POST is the session
        read, the account read and one INSERT (no response UPDATE, no
        session write).
        """
        self._enable_submit_first()
        user = get_user_model().objects.create_user(username="budget-submit-first")
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get(self.url).status_code, 200)

        response, routed = self._routed_post(
            client, {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(response.status_code, 302)
        measured = _measured(routed.statements)
        surveys = _surveys(measured)
        inserts = [sql for sql in surveys if sql.startswith("INSERT")]
        self.assertEqual(len(inserts), 1, routed.describe())
        self.assertEqual(
            [sql for sql in surveys if sql.startswith(("SELECT", "UPDATE"))],
            [],
            routed.describe(),
        )
        self.assertLessEqual(len(measured), 3, routed.describe())
        stored = SurveyResponse.objects.get()
        self.assertEqual(stored.user_id, user.pk)
        self.assertEqual(stored.answers, {"role": "ds"})
        # No session reference was written, yet the thanks page still
        # resolves the owned response for the signed-in submitter.
        thanks = client.get(reverse("surveys:thanks", args=["budget-survey"]))
        self.assertEqual(thanks.context["state"], "member")
        self.assertEqual(thanks.context["response_id"], stored.pk)

    def test_anon_post_submit_first_coalesces_to_insert_plus_session(self) -> None:
        """Anonymous submit-first: the response INSERT plus the session write."""
        self._enable_submit_first()
        warm = Client()
        self.assertEqual(warm.get(self.url).status_code, 200)

        response, routed = self._routed_post(
            Client(), {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(response.status_code, 302)
        measured = _measured(routed.statements)
        surveys = _surveys(measured)
        inserts = [sql for sql in surveys if sql.startswith("INSERT")]
        self.assertEqual(len(inserts), 1, routed.describe())
        self.assertEqual(
            [sql for sql in surveys if sql.startswith(("SELECT", "UPDATE"))],
            [],
            routed.describe(),
        )
        self.assertLessEqual(len(measured), 2, routed.describe())

    def test_submit_first_signed_in_repeat_token_stays_owned(self) -> None:
        """A repeated token from the owner replays to thanks; a stranger's does not."""
        self._enable_submit_first()
        user = get_user_model().objects.create_user(username="budget-repeat")
        client = Client()
        client.force_login(user)
        token = str(uuid.uuid4())
        first = client.post(self.url, {"q_role": "ds", "submission_token": token})
        self.assertEqual(first.status_code, 302)
        second = client.post(self.url, {"q_role": "other", "submission_token": token})
        self.assertEqual(second.status_code, 302)
        self.assertEqual(SurveyResponse.objects.count(), 1)
        self.assertEqual(SurveyResponse.objects.get().answers, {"role": "ds"})

        stranger = get_user_model().objects.create_user(username="budget-stranger")
        intruder = Client()
        intruder.force_login(stranger)
        denied = intruder.post(self.url, {"q_role": "other", "submission_token": token})
        self.assertEqual(denied.status_code, 200)
        self.assertEqual(denied.context["state"], "saved")
        self.assertEqual(SurveyResponse.objects.count(), 1)
