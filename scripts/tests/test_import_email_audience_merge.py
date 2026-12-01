"""The email audience merge follows _docs/architecture/email-audience-merge.md."""

from __future__ import annotations

import csv
import json
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

import scripts.prod
from scripts.prod import import_email_audience_merge as merge

T0 = datetime(2026, 1, 1, tzinfo=UTC)
T1 = datetime(2026, 6, 1, tzinfo=UTC)
BULK_AT = datetime(2026, 8, 25, 8, 50, tzinfo=UTC)


def _cmp_export(path: Path, registrations: list[tuple], events: list[tuple] | None = None) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE courses_registrationcampaign (id INTEGER PRIMARY KEY, slug TEXT);
        CREATE TABLE courses_courseregistration (
            id INTEGER PRIMARY KEY, email TEXT, email_normalized TEXT,
            accepted_newsletter BOOL, email_confirmed BOOL, created_at TEXT, campaign_id INT,
            source TEXT);
        CREATE TABLE data_datamailercontactevent (
            id INTEGER PRIMARY KEY, email TEXT, event_type TEXT, occurred_at TEXT, audience TEXT);
        CREATE TABLE accounts_customuser (id INTEGER PRIMARY KEY, email TEXT);
        INSERT INTO courses_registrationcampaign VALUES (1, 'de-zoomcamp');
        """
    )
    connection.executemany(
        "INSERT INTO courses_courseregistration "
        "(email, email_normalized, accepted_newsletter, email_confirmed, created_at, campaign_id, "
        "source) VALUES (?, ?, ?, ?, ?, 1, ?)",
        [
            (e, e.lower(), a, c, at, *rest) if rest else (e, e.lower(), a, c, at, "")
            for e, a, c, at, *rest in registrations
        ],
    )
    connection.executemany(
        "INSERT INTO data_datamailercontactevent (email, event_type, occurred_at, audience) "
        "VALUES (?, ?, ?, ?)",
        events or [],
    )
    connection.commit()
    connection.close()


def _csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _mailchimp(directory: Path, subscribed=(), unsubscribed=(), cleaned=()) -> None:
    directory.mkdir()
    _csv(
        directory / "subscribed_email_audience_export_abc123.csv",
        ["Email Address", "OPTIN_TIME", "CONFIRM_TIME", "LAST_CHANGED"],
        [
            [e, "2021-01-01 00:00:00", "2021-01-01 00:00:00", "2021-01-01 00:00:00"]
            for e in subscribed
        ],
    )
    _csv(
        directory / "unsubscribed_email_audience_export_abc123.csv",
        ["Email Address", "OPTIN_TIME", "CONFIRM_TIME", "UNSUB_TIME"],
        [[e, "2021-01-01 00:00:00", "", "2026-03-01 00:00:00"] for e in unsubscribed],
    )
    _csv(
        directory / "cleaned_email_audience_export_abc123.csv",
        ["Email Address", "OPTIN_TIME", "CONFIRM_TIME", "CLEAN_TIME"],
        [[e, "", "", "2026-03-01 00:00:00"] for e in cleaned],
    )


API_HEADER = ["id", "email_address", "status", "timestamp_signup", "timestamp_opt", "last_changed"]


def _mailchimp_api(directory: Path, subscribed=(), unsubscribed=(), cleaned=()) -> None:
    """A Marketing API members dump: one ``<audience>_<status>.csv`` per status."""

    directory.mkdir()
    for state, emails, changed in (
        ("subscribed", subscribed, "2021-01-01T00:00:00+00:00"),
        ("unsubscribed", unsubscribed, "2026-03-01T00:00:00+00:00"),
        ("cleaned", cleaned, "2026-03-01T00:00:00+00:00"),
    ):
        _csv(
            directory / f"DataTalks_{state}.csv",
            API_HEADER,
            [
                [str(i), e, state, "", "2021-01-01T00:00:00+00:00", changed]
                for i, e in enumerate(emails)
            ],
        )


RELAY_HEADER = [
    "email",
    "audience",
    "client",
    "subscription_status",
    "subscription_created_at",
    "subscription_verified_at",
    "unsubscribed_at",
    "global_unsubscribed_at",
    "hard_bounced_at",
    "complained_at",
]


class DecideTests(SimpleTestCase):
    def test_an_opt_out_anywhere_wins_over_consent_everywhere_else(self) -> None:
        verdict = merge.decide(
            [
                merge.Evidence("cmp", merge.CONSENT, T1),
                merge.Evidence("mailchimp", merge.UNSUBSCRIBED, T0),
            ]
        )
        self.assertEqual(verdict.status, "unsubscribed")
        self.assertTrue(verdict.conflict)
        self.assertTrue(verdict.reconsent_after_opt_out)

    def test_a_bounce_or_complaint_outranks_an_unsubscribe(self) -> None:
        for kind in (merge.BOUNCED, merge.COMPLAINED):
            verdict = merge.decide(
                [merge.Evidence("relay", kind, T0), merge.Evidence("cmp", merge.UNSUBSCRIBED, T0)]
            )
            self.assertEqual(verdict.status, "suppressed")

    def test_neutral_evidence_is_never_consent(self) -> None:
        for kind in merge.NEUTRAL_KINDS:
            self.assertEqual(merge.decide([merge.Evidence("cmp", kind, T0)]).status, "no_evidence")

    def test_a_bulk_import_row_is_consent_kept_apart_from_form_consent(self) -> None:
        bulk = merge.Evidence("cmp", merge.CMP_BULK_IMPORT, BULK_AT)
        verdict = merge.decide([bulk])
        self.assertEqual(verdict.status, "subscribed")
        self.assertEqual(verdict.consent_origins, {"cmp-bulk-import"})
        row = merge.relay_import_row("a@example.invalid", verdict)
        assert row is not None
        self.assertEqual(row["tags"], "consent-cmp-bulk-import")
        both = merge.decide([bulk, merge.Evidence("cmp", merge.CONSENT, T1)])
        row = merge.relay_import_row("a@example.invalid", both)
        assert row is not None
        self.assertEqual(row["tags"], "consent-cmp;consent-cmp-bulk-import")

    def test_a_bulk_row_and_a_later_mailchimp_unsubscribe_stays_out(self) -> None:
        verdict = merge.decide(
            [
                merge.Evidence("cmp", merge.CMP_BULK_IMPORT, BULK_AT),
                merge.Evidence("mailchimp", merge.UNSUBSCRIBED, datetime(2026, 10, 1, tzinfo=UTC)),
            ]
        )
        self.assertEqual(verdict.status, "unsubscribed")
        row = merge.relay_import_row("a@example.invalid", verdict)
        assert row is not None
        self.assertEqual(row["subscription_status"], "unsubscribed")

    def test_a_bulk_rows_import_time_is_not_consent_after_an_opt_out(self) -> None:
        verdict = merge.decide(
            [
                merge.Evidence("cmp", merge.CMP_BULK_IMPORT, BULK_AT),
                merge.Evidence("mailchimp", merge.UNSUBSCRIBED, T1),
            ]
        )
        self.assertEqual(verdict.status, "unsubscribed")
        self.assertFalse(verdict.reconsent_after_opt_out)

    def test_only_the_bulk_imports_rows_without_the_box_are_bulk_consent(self) -> None:
        self.assertTrue(merge.is_cmp_bulk_import(0, "", BULK_AT))
        self.assertTrue(merge.is_cmp_bulk_import(0, None, BULK_AT))
        self.assertFalse(merge.is_cmp_bulk_import(1, "", BULK_AT))  # form consent already
        self.assertFalse(merge.is_cmp_bulk_import(0, "xsell", BULK_AT))  # a cross-sell copy
        self.assertFalse(merge.is_cmp_bulk_import(0, "", T1))  # not the import
        self.assertFalse(merge.is_cmp_bulk_import(0, "", None))

    def test_an_unsubscribed_row_never_asks_relay_to_resubscribe(self) -> None:
        verdict = merge.decide(
            [merge.Evidence("cmp", merge.CONSENT, T1), merge.Evidence("relay", merge.BOUNCED, T0)]
        )
        row = merge.relay_import_row("a@example.invalid", verdict)
        assert row is not None
        self.assertEqual(row["subscription_status"], "unsubscribed")
        self.assertEqual(row["unsubscribed"], "true")
        self.assertEqual(row["hard_bounced"], "true")

    def test_short_utc_offsets_and_naive_values_parse_as_utc(self) -> None:
        self.assertEqual(
            merge.parse_timestamp("2026-08-25 05:56:48+00"),
            datetime(2026, 8, 25, 5, 56, 48, tzinfo=UTC),
        )
        self.assertEqual(
            merge.parse_timestamp("2021-01-01 00:00:00"), datetime(2021, 1, 1, tzinfo=UTC)
        )
        self.assertIsNone(merge.parse_timestamp(""))

    def test_it_is_a_typed_dry_run_first_operator_command(self) -> None:
        self.assertEqual(merge.SYNC_MODEL, "one-time")
        self.assertFalse(merge.BOOTSTRAPS_EMPTY_DATABASE)
        self.assertIn("import_email_audience_merge", scripts.prod.SCRIPT_COMMAND_EXCLUSIONS)


class MailchimpLayoutTests(SimpleTestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def _evidence(self, directory: Path) -> tuple[dict, dict]:
        ledger = merge.Ledger()
        merge.read_mailchimp(directory, ledger)
        return dict(ledger.evidence), ledger.inputs["mailchimp"]

    def test_an_api_members_dump_reads_like_the_ui_export(self) -> None:
        people = {
            "subscribed": ["Sub@example.invalid"],
            "unsubscribed": ["unsub@example.invalid"],
            "cleaned": ["gone@example.invalid"],
        }
        _mailchimp(self.tmp / "ui", **people)
        _mailchimp_api(self.tmp / "api", **people)
        ui, ui_inputs = self._evidence(self.tmp / "ui")
        api, api_inputs = self._evidence(self.tmp / "api")
        strip = {e: {(i.kind, i.at) for i in items} for e, items in ui.items()}
        self.assertEqual(strip, {e: {(i.kind, i.at) for i in items} for e, items in api.items()})
        self.assertEqual(
            strip["unsub@example.invalid"],
            {(merge.UNSUBSCRIBED, datetime(2026, 3, 1, tzinfo=UTC))},
        )
        self.assertEqual((ui_inputs["layout"], api_inputs["layout"]), ("ui-export", "members-api"))
        for key in ("subscribed", "unsubscribed", "cleaned"):
            self.assertEqual(api_inputs[key], 1)
        self.assertEqual(api_inputs["latest_member_change"], "2026-03-01")

    def test_an_unsubscribed_file_is_never_read_as_the_subscribed_one(self) -> None:
        _mailchimp_api(self.tmp / "api", unsubscribed=["unsub@example.invalid"])
        evidence, _ = self._evidence(self.tmp / "api")
        self.assertEqual({i.kind for i in evidence["unsub@example.invalid"]}, {merge.UNSUBSCRIBED})

    def test_a_row_whose_status_disagrees_with_its_file_is_refused(self) -> None:
        _mailchimp_api(self.tmp / "api", subscribed=["a@example.invalid"])
        _csv(
            self.tmp / "api" / "DataTalks_subscribed.csv",
            API_HEADER,
            [["1", "a@example.invalid", "unsubscribed", "", "", "2026-01-01T00:00:00+00:00"]],
        )
        with self.assertRaisesMessage(merge.AudienceMergeError, "status-mismatch-subscribed"):
            self._evidence(self.tmp / "api")

    def test_mixed_or_incomplete_exports_are_refused(self) -> None:
        _mailchimp(self.tmp / "mixed")
        _csv(self.tmp / "mixed" / "DataTalks_subscribed.csv", API_HEADER, [])
        with self.assertRaisesMessage(merge.AudienceMergeError, "mixed-layouts"):
            self._evidence(self.tmp / "mixed")
        _mailchimp_api(self.tmp / "partial")
        (self.tmp / "partial" / "DataTalks_cleaned.csv").unlink()
        with self.assertRaisesMessage(merge.AudienceMergeError, "missing-cleaned"):
            self._evidence(self.tmp / "partial")


class RelayLayoutTests(SimpleTestCase):
    OPERATOR_HEADER = [
        "email",
        "audience",
        "client",
        "tags",
        "subscription_status",
        "verified",
        "verified_at",
        "global_unsubscribed",
        "hard_bounced",
        "complained",
        "unsubscribed",
        "unsubscribed_at",
        "unsubscribe_reason",
        "updated_at",
    ]

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def _operator_row(self, email, audience, client, status, **flags) -> list[str]:
        unsub_at = "2026-05-01T00:00:00+00:00" if status == "unsubscribed" else ""
        return [
            email,
            audience,
            client,
            "",
            status,
            "True",
            "2026-01-01T00:00:00+00:00",
            str(flags.get("global_unsubscribed", False)),
            str(flags.get("hard_bounced", False)),
            str(flags.get("complained", False)),
            str(status == "unsubscribed"),
            unsub_at,
            "",
            "2026-06-01T00:00:00+00:00",
        ]

    def _read(self, directory: Path) -> tuple[dict, dict]:
        ledger = merge.Ledger()
        merge.read_relay(directory, ledger)
        return dict(ledger.evidence), ledger.inputs["relay"]

    def test_operator_full_csv_exports_read_per_scope(self) -> None:
        directory = self.tmp / "relay"
        directory.mkdir()
        _csv(
            directory / "relay-dtc-dtc-newsletter.csv",
            self.OPERATOR_HEADER,
            [
                self._operator_row("sub@example.invalid", "dtc", "dtc-newsletter", "subscribed"),
                self._operator_row("left@example.invalid", "dtc", "dtc-newsletter", "unsubscribed"),
                self._operator_row(
                    "global@example.invalid", "dtc", "dtc-newsletter", "", global_unsubscribed=True
                ),
            ],
        )
        _csv(
            directory / "relay-dtc-courses-dtc-courses.csv",
            self.OPERATOR_HEADER,
            [
                self._operator_row(
                    "course@example.invalid", "dtc-courses", "dtc-courses", "subscribed"
                ),
                self._operator_row(
                    "bounce@example.invalid",
                    "dtc-courses",
                    "dtc-courses",
                    "subscribed",
                    hard_bounced=True,
                ),
            ],
        )
        evidence, inputs = self._read(directory)
        kinds = {e: {(i.kind, i.at) for i in items} for e, items in evidence.items()}
        self.assertEqual(kinds["sub@example.invalid"], {(merge.CONSENT, T0)})
        self.assertEqual(
            kinds["left@example.invalid"],
            {(merge.UNSUBSCRIBED, datetime(2026, 5, 1, tzinfo=UTC))},
        )
        # The operator CSV holds suppressions as booleans: an opt-out without a time.
        self.assertEqual(kinds["global@example.invalid"], {(merge.UNSUBSCRIBED, None)})
        self.assertEqual(merge.decide(evidence["global@example.invalid"]).status, "unsubscribed")
        self.assertEqual(
            kinds["course@example.invalid"], {("relay_course_audience_subscribed", T0)}
        )
        self.assertEqual(merge.decide(evidence["bounce@example.invalid"]).status, "suppressed")
        self.assertEqual((inputs["layout"], inputs["files"]), ("operator-csv", 2))

    def test_mixed_or_unknown_relay_files_are_refused(self) -> None:
        directory = self.tmp / "mixed"
        directory.mkdir()
        _csv(directory / merge.RELAY_CONTACTS_FILE, RELAY_HEADER, [])
        _csv(directory / "relay-dtc.csv", self.OPERATOR_HEADER, [])
        with self.assertRaisesMessage(merge.AudienceMergeError, "mixed-layouts"):
            self._read(directory)
        unknown = self.tmp / "unknown"
        unknown.mkdir()
        _csv(unknown / "notes.csv", ["email"], [])
        with self.assertRaisesMessage(merge.AudienceMergeError, "missing-columns"):
            self._read(unknown)
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaisesMessage(merge.AudienceMergeError, "missing-contacts-file"):
            self._read(empty)


class MergeRunTests(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.cmp = self.tmp / "cmp.db"
        _cmp_export(
            self.cmp,
            [
                ("both@example.invalid", 1, 1, "2026-08-25 05:56:48.630321+00"),
                ("cmponly@example.invalid", 1, 1, "2026-08-25 05:56:48+00"),
                ("nobox@example.invalid", 0, 1, "2026-09-02 10:00:00+00"),
                ("xsell@example.invalid", 0, 1, "2026-08-25 05:56:48+00", "xsell"),
                ("unconfirmed@example.invalid", 1, 0, "2026-08-25 05:56:48+00"),
                ("reconsent@example.invalid", 1, 1, "2026-09-01 00:00:00+00"),
                ("bulk@example.invalid", 0, 1, "2026-08-25 08:50:48.1933+00"),
                ("bulkout@example.invalid", 0, 1, "2026-08-25 08:50:48+00"),
                ("bulkunconfirmed@example.invalid", 0, 0, "2026-08-25 08:50:48+00"),
            ],
            [
                (
                    "cmpbounce@example.invalid",
                    "contact.hard_bounced",
                    "2026-07-01 00:00:00+00",
                    "dtc-courses",
                ),
                (
                    "load@example.invalid",
                    "contact.hard_bounced",
                    "2026-07-01 00:00:00+00",
                    "relay240-loadtest",
                ),
            ],
        )
        self.mailchimp = self.tmp / "mailchimp"
        _mailchimp(
            self.mailchimp,
            subscribed=["mconly@example.invalid", "cmpbounce@example.invalid"],
            unsubscribed=["reconsent@example.invalid", "bulkout@example.invalid"],
            cleaned=["cleaned@example.invalid"],
        )
        self.relay = self.tmp / "relay"
        self.relay.mkdir()
        _csv(
            self.relay / merge.RELAY_CONTACTS_FILE,
            RELAY_HEADER,
            [
                [
                    "both@example.invalid",
                    "dtc",
                    "dtc-newsletter",
                    "subscribed",
                    "2026-01-01T00:00:00+00:00",
                    "",
                    "",
                    "",
                    "",
                    "",
                ],
                [
                    "relayonly@example.invalid",
                    "dtc",
                    "dtc-newsletter",
                    "subscribed",
                    "2026-01-01T00:00:00+00:00",
                    "",
                    "",
                    "",
                    "",
                    "",
                ],
                [
                    "pending@example.invalid",
                    "dtc",
                    "dtc-newsletter",
                    "pending",
                    "2026-01-01T00:00:00+00:00",
                    "",
                    "",
                    "",
                    "",
                    "",
                ],
                [
                    "complaint@example.invalid",
                    "dtc",
                    "dtc-newsletter",
                    "subscribed",
                    "2026-01-01T00:00:00+00:00",
                    "",
                    "",
                    "",
                    "",
                    "2026-05-01T00:00:00+00:00",
                ],
            ],
        )
        user_model = get_user_model()
        self.cmponly = user_model.objects.create(
            username="cmponly", email="CmpOnly@example.invalid", newsletter_subscribed=False
        )
        # Accounts created before the default turned false (accounts 0012)
        # hold true without any consent; the merge is what corrects them.
        self.nobox = user_model.objects.create(
            username="nobox", email="nobox@example.invalid", newsletter_subscribed=True
        )
        self.decided = user_model.objects.create(
            username="decided", email="sitedecided@example.invalid", newsletter_subscribed=True
        )
        user_model.objects.filter(pk=self.decided.pk).update(newsletter_preference_changed_at=T1)
        self.reconsent = user_model.objects.create(
            username="reconsent", email="reconsent@example.invalid", newsletter_subscribed=True
        )
        user_model.objects.filter(pk=self.reconsent.pk).update(newsletter_preference_changed_at=T1)

    def _run(self, *, apply: bool, name: str) -> dict:
        return merge.run(
            cmp_export=self.cmp,
            mailchimp_export_dir=self.mailchimp,
            relay_export_dir=self.relay,
            output_dir=self.tmp / name,
            apply=apply,
        )

    def test_buckets_follow_the_rules(self) -> None:
        report = self._run(apply=False, name="dry")
        buckets = report["buckets"]
        self.assertEqual(buckets["both_cmp_and_relay_subscribed"], 1)
        self.assertEqual(buckets["cmp_only"], 1)
        self.assertEqual(buckets["relay_only"], 1)
        self.assertEqual(buckets["mailchimp_only"], 1)
        self.assertEqual(buckets["site_only"], 1)
        self.assertEqual(buckets["cmp_bulk_import_only"], 1)
        # reconsent: Mailchimp unsubscribe beats the later CMP registration;
        # bulkout: the Mailchimp unsubscribe beats the bulk import.
        self.assertEqual(buckets["unsubscribed_somewhere"], 2)
        # cleaned (Mailchimp), cmpbounce (CMP), complaint (Relay); the load test is ignored.
        self.assertEqual(buckets["bounced_or_complained"], 3)
        # reconsent, bulkout and cmpbounce had consent in a source other than the opt-out's.
        self.assertEqual(buckets["conflicting"], 3)
        # The bulk import's time is not a consent time, so bulkout is not counted.
        self.assertEqual(report["conflicts"]["consent_newer_than_latest_opt_out"], 1)
        # nobox (a later no-box row), xsell (a cross-sell copy), unconfirmed,
        # bulkunconfirmed (the unconfirmed-address rule applies to bulk rows), pending.
        self.assertEqual(buckets["no_consent_evidence"], 5)
        self.assertEqual(
            report["cmp_bulk_import"],
            {
                "addresses": 2,
                "subscribed": 1,
                "added_by_bulk_import_alone": 1,
                "kept_out_by_opt_out": 1,
                "kept_out_by_opt_out_without_other_consent": 1,
            },
        )
        cmp_inputs = report["inputs"]["cmp"]
        self.assertEqual(cmp_inputs["registrations_cmp_bulk_import"], 2)
        self.assertEqual(cmp_inputs["registrations_cmp_bulk_import_unconfirmed_email"], 1)
        self.assertEqual(cmp_inputs["registrations_cmp_registration_without_box"], 2)

    def test_dry_run_writes_no_account_and_apply_is_idempotent(self) -> None:
        dry = self._run(apply=False, name="dry")
        self.cmponly.refresh_from_db()
        self.assertFalse(self.cmponly.newsletter_subscribed)
        self.assertEqual(dry["site_accounts"]["to_true"], 1)

        first = self._run(apply=True, name="apply-1")
        self.assertEqual(first["site_accounts"]["to_true"], 1)
        user_model = get_user_model()
        values = dict(user_model.objects.values_list("username", "newsletter_subscribed"))
        self.assertTrue(values["cmponly"])
        self.assertFalse(values["nobox"])  # registered without the box: never added
        self.assertTrue(values["decided"])  # a member's own decision is kept...
        self.assertFalse(values["reconsent"])  # ...unless an opt-out exists somewhere
        self.assertIsNone(
            user_model.objects.get(username="cmponly").newsletter_preference_changed_at
        )

        second = self._run(apply=True, name="apply-2")
        self.assertEqual(second["site_accounts"]["to_true"], 0)
        self.assertEqual(second["site_accounts"]["to_false"], 0)
        self.assertEqual(user_model.objects.count(), 4)  # never creates an account

    def test_outputs_are_private_and_the_report_holds_no_address(self) -> None:
        self._run(apply=False, name="out")
        out = self.tmp / "out"
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        for name in (
            "report.json",
            "relay-import-dtc.csv",
            "evidence.jsonl",
            "site-account-changes.json",
        ):
            self.assertEqual((out / name).stat().st_mode & 0o777, 0o600)
        self.assertNotIn("@", (out / "report.json").read_text())
        rows = list(csv.DictReader((out / "relay-import-dtc.csv").open()))
        self.assertEqual(
            {r["email"] for r in rows if r["subscription_status"] == "subscribed"},
            {
                "both@example.invalid",
                "cmponly@example.invalid",
                "relayonly@example.invalid",
                "mconly@example.invalid",
                "sitedecided@example.invalid",  # a member's own stamped "yes"
                "bulk@example.invalid",  # the 2026-08-25 bulk import
            },
        )
        tags = {r["email"]: r["tags"] for r in rows}
        self.assertEqual(tags["bulk@example.invalid"], "consent-cmp-bulk-import")
        self.assertEqual(tags["cmponly@example.invalid"], "consent-cmp")
        bulkout = next(r for r in rows if r["email"] == "bulkout@example.invalid")
        self.assertEqual(bulkout["subscription_status"], "unsubscribed")
        changes = json.loads((out / "site-account-changes.json").read_text())
        self.assertEqual(changes["to_true"], [self.cmponly.pk])

    def test_output_inside_the_repository_is_refused(self) -> None:
        with self.assertRaises(merge.AudienceMergeError):
            merge.run(
                cmp_export=self.cmp,
                mailchimp_export_dir=None,
                relay_export_dir=None,
                output_dir=merge.PROJECT_ROOT / ".tmp" / "audience-test",
                apply=False,
            )
