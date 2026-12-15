"""Join codes: creation, the seat lifecycle (reserve, release, deduct) and the counts."""

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.utils import timezone

from slack_access import join_codes, services
from slack_access.models import (
    Application,
    Membership,
    RosterMember,
    RosterSnapshot,
    SlackJoinCode,
    SlackJoinCodeUse,
)

CODE = "DTC-LIVE-26"
NOW = timezone.now()
WINDOW = {"starts_at": NOW - timedelta(minutes=1), "expires_at": NOW + timedelta(hours=2)}
WORKSPACE = "TTESTWP"


class _CapturedLogs:
    """Every log record emitted inside the block, formatted."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.handler = logging.Handler()
        self.formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")

    def __enter__(self):
        self.handler.emit = lambda record: self.lines.append(  # type: ignore[method-assign]
            self.formatter.format(record)
        )
        logging.getLogger().addHandler(self.handler)
        logging.getLogger().setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc):
        logging.getLogger().removeHandler(self.handler)
        return False


class JoinCodeBase(TestCase):
    def person(self, name, *, verified=True):
        from allauth.account.models import EmailAddress

        user = get_user_model().objects.create_user(username=name, email=f"dev+{name}@dtcdev.click")
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def code(self, *, max_joins=None, enabled=True, code=CODE, label="December stream", **window):
        return join_codes.create_join_code(
            label=label,
            code=code,
            created_by=self.owner,
            max_joins=max_joins,
            **{**WINDOW, **window},
        )

    def disable(self, code):
        return SlackJoinCode.objects.filter(pk=code.pk).update(enabled=False)

    def setUp(self):
        self.owner = self.person("code-owner", verified=True)
        self.code_row = self.code(max_joins=2)

    def deliveries(self):
        from community_base.mail.models import EmailDelivery

        return EmailDelivery.objects.filter(template_key="slack-access")


class CreationTests(JoinCodeBase):
    def test_only_the_digest_is_stored(self):
        row = self.code_row
        self.assertEqual(row.digest, join_codes.join_code_digest(CODE))
        self.assertNotIn(CODE, str(row))
        self.assertNotIn(CODE, repr(row.__dict__))
        self.assertNotIn("December", str(row))
        self.assertEqual(str(row), f"slack-join-code:{row.pk}")

    def test_case_spaces_and_separators_are_the_same_code(self):
        self.assertEqual(join_codes.normalize_join_code("  dtc live-26 "), "DTCLIVE26")
        self.assertEqual(join_codes.normalize_join_code("DTC_LIVE_26"), "DTCLIVE26")
        for bad in ("", "short", "a" * 33, "DTCLIVE26!", "DT LIVE 26?", None, 42):
            with self.subTest(bad=bad):
                self.assertEqual(join_codes.normalize_join_code(bad), "")

    def test_typed_variants_find_the_same_row(self):
        for typed in ("dtclive26", "DTC LIVE 26", "dtc_live_26"):
            with self.subTest(typed=typed):
                self.assertEqual(join_codes.usable_join_code(typed).pk, self.code_row.pk)

    def test_bad_input_is_refused_with_value_error(self):
        cases: dict[str, dict[str, object]] = {
            "label": {"label": "  "},
            "long label": {"label": "x" * 121},
            "code": {"code": "abc"},
            "window": {"expires_at": NOW},
            "naive": {"starts_at": NOW.replace(tzinfo=None)},
        }
        for name, change in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.code(**change)  # type: ignore[arg-type]
        for max_joins in (0, -1, True, "5", 2.5):
            with self.subTest(max_joins=max_joins), self.assertRaises(ValueError):
                self.code(max_joins=max_joins)
        self.assertEqual(SlackJoinCode.objects.count(), 1)

    def test_a_code_exists_once_forever(self):
        self.disable(self.code_row)
        with self.assertRaises(ValueError):
            self.code()
        self.assertEqual(SlackJoinCode.objects.count(), 1)

    def test_unusable_reasons(self):
        self.code(code="DTCLATER1", starts_at=NOW + timedelta(hours=1))
        self.code(
            code="DTCPAST01",
            starts_at=NOW - timedelta(hours=2),
            expires_at=NOW - timedelta(seconds=1),
        )
        self.disable(self.code(code="DTOFF001"))
        cases = (
            ("NOPE00001", NOW, "unknown"),
            (CODE, NOW, None),
            (CODE, NOW + timedelta(days=3), "expired"),
            ("DTCLATER1", NOW, "not_started"),
            ("DTCLATER1", NOW + timedelta(hours=1, minutes=30), None),
            ("DTCPAST01", NOW, "expired"),
            ("DTOFF001", NOW, "revoked"),
        )
        for code, moment, reason in cases:
            with self.subTest(code=code, moment=moment):
                if reason is None:
                    self.assertIsNotNone(join_codes.usable_join_code(code, now=moment))
                    continue
                with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
                    join_codes.usable_join_code(code, now=moment)
                self.assertEqual(seen.exception.reason, reason)
                self.assertEqual(join_codes.message(reason), join_codes.MESSAGES[reason])

    def test_the_code_is_never_logged(self):
        person = self.person("code-logger")
        with _CapturedLogs() as logs:
            services.apply(person)
            join_codes.confirm_code_join(application=Application.objects.get(user=person))
            with self.assertRaises(join_codes.JoinCodeUnavailable):
                join_codes.usable_join_code("NOPE00001")
            with self.assertRaises(ValueError):
                join_codes.create_join_code(label="x", code="short", created_by=None, **WINDOW)
            SlackJoinCode.objects.with_counts().first()
        text = "\n".join(logs.lines)
        self.assertNotIn(CODE, text)
        self.assertNotIn("DTCLIVE26", text)
        self.assertNotIn("dtclive26", text.lower())


class SeatTests(JoinCodeBase):
    """Seats as the real approval leaves them: one per request approved through the code."""

    def setUp(self):
        super().setUp()
        self.first = self.approved("seat-first")
        self.second = self.approved("seat-second")

    def approved(self, name, *, code=CODE):
        from slack_access.join_code_approval import join_with_code

        return join_with_code(self.person(name), code=code)

    def counts(self, row=None):
        row = SlackJoinCode.objects.with_counts().get(pk=(row or self.code_row).pk)
        return row.joined_count, row.reserved_count, row.remaining

    def test_a_seat_is_held_while_the_invitation_is_valid(self):
        self.assertEqual(self.counts(), (0, 2, 0))
        self.assertEqual(SlackJoinCodeUse.objects.get(application=self.first).state, "reserved")
        plain = SlackJoinCode.objects.get(pk=self.code_row.pk)
        self.assertEqual((plain.joined_count, plain.reserved_count, plain.remaining), (0, 2, 0))

    def test_no_seat_no_reservation(self):
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            self.approved("seat-third")
        self.assertEqual(seen.exception.reason, "full")
        self.assertFalse(
            SlackJoinCodeUse.objects.filter(application__user__username="seat-third").exists()
        )
        self.assertFalse(Application.objects.filter(user__username="seat-third").exists())
        self.assertEqual(self.deliveries().count(), 2)

    def test_unlimited_code_never_fills(self):
        unlimited = self.code(max_joins=None, code="DTCFREE01")
        for index in range(5):
            self.approved(f"free-{index}", code="DTCFREE01")
        self.assertEqual(self.counts(unlimited), (0, 5, None))

    def test_a_consumed_invitation_keeps_its_seat_past_its_validity(self):
        """The redeemed seat is held however late the join is; the unused one lapses."""
        Application.objects.filter(pk=self.first.pk).update(
            redirect_digest="",
            redirect_consumed_at=timezone.now() - timedelta(hours=23),
            redirect_issued_at=timezone.now() - timedelta(hours=25),
        )
        later = timezone.now() + timedelta(hours=48)
        self.assertEqual(self.counts(), (0, 2, 0))
        self.assertEqual(list(join_codes.lapsed_uses(self.code_row)), [])
        lapsed = list(join_codes.lapsed_uses(self.code_row, now=later))
        self.assertEqual([use.application_id for use in lapsed], [self.second.pk])
        third = services.apply(self.person("seat-third"))
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            join_codes.reserve_seat(self.code_row, third)
        self.assertEqual(seen.exception.reason, "full")
        use = SlackJoinCodeUse.objects.get(application=self.first)
        self.assertEqual(use.state, "reserved")
        self.assertIsNone(use.released_at)

    def test_lapsed_invitations_release_their_seats(self):
        Application.objects.filter(pk=self.first.pk).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )
        self.assertEqual(self.counts(), (0, 1, 1))
        self.approved("seat-third")
        self.assertEqual(self.counts(), (0, 2, 0))
        self.assertEqual(SlackJoinCodeUse.objects.get(application=self.first).state, "released")

    def test_invalidated_invitations_release_their_seats(self):
        for change in ({"state": Application.State.BANNED}, {"state": Application.State.PENDING}):
            with self.subTest(change=change):
                Application.objects.filter(pk=self.first.pk).update(**change)
                self.assertEqual(self.counts(), (0, 1, 1))
        Application.objects.filter(pk=self.first.pk).update(
            state=Application.State.APPROVED, redirect_digest="", redirect_consumed_at=None
        )
        self.assertEqual(self.counts(), (0, 1, 1))

    def test_revoked_code_refuses_even_with_free_seats(self):
        spare = self.code(max_joins=5, code="DTSPARE01")
        self.disable(spare)
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            self.approved("seat-third", code="DTSPARE01")
        self.assertEqual(seen.exception.reason, "revoked")
        self.assertEqual(self.counts(spare), (0, 0, 5))
        self.assertEqual(self.counts(), (0, 2, 0))

    def test_confirmed_join_is_deducted_once_and_never_reset(self):
        self.assertTrue(join_codes.confirm_code_join(application=self.first))
        self.assertIsNone(join_codes.confirm_code_join(application=self.first))
        self.assertEqual(self.counts(), (1, 1, 0))
        SlackJoinCode.objects.filter(pk=self.code_row.pk).update(max_joins=5)
        with self.assertRaises(PermissionDenied):
            join_codes.reserve_seat(self.code_row, self.first)
        self.assertEqual(SlackJoinCodeUse.objects.get(application=self.first).state, "joined")
        self.assertEqual(self.counts(), (1, 1, 3))

    def test_delayed_confirmation_after_release_is_still_counted(self):
        Application.objects.filter(pk=self.first.pk).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )
        join_codes.release_lapsed(self.code_row)
        use = SlackJoinCodeUse.objects.get(application=self.first)
        self.assertEqual(use.state, "released")
        self.assertTrue(join_codes.confirm_code_join(application=self.first))
        self.assertEqual(self.counts(), (1, 1, 0))

    def test_the_last_seat_survives_a_delayed_callback(self):
        """A redemption holds the last seat however late the join is reported.

        One seat: the person redeems late in the invite's validity, the Slack
        join is reported hours after the invitation would have expired. Nobody
        else may take the seat in that window; the confirmation turns it into
        the one deduction, and nobody may take it afterwards either.
        """
        single = self.code(max_joins=1, code="CODEONE03")
        first = self.approved("seat-delayed", code="CODEONE03")
        Application.objects.filter(pk=first.pk).update(
            redirect_digest="",
            redirect_consumed_at=timezone.now() - timedelta(hours=1),
            redirect_issued_at=timezone.now() - timedelta(hours=25),
        )
        later = timezone.now() + timedelta(hours=1)
        waiting = services.apply(self.person("seat-waiting"))
        self.assertEqual(list(join_codes.lapsed_uses(single, now=later)), [])
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            join_codes.reserve_seat(single, waiting, now=later)
        self.assertEqual(seen.exception.reason, "full")
        self.assertTrue(join_codes.confirm_code_join(application=first))
        self.assertEqual(self.counts(single), (1, 0, 0))
        with self.assertRaises(join_codes.JoinCodeUnavailable) as seen:
            join_codes.reserve_seat(single, waiting, now=later)
        self.assertEqual(seen.exception.reason, "full")
        self.assertFalse(SlackJoinCodeUse.objects.filter(application=waiting).exists())

    def test_a_consumed_invite_never_holds_a_seat_of_another_code(self):
        other = self.code(code="DTOTHER02")
        Application.objects.filter(pk=self.first.pk).update(
            redirect_digest="",
            redirect_consumed_at=timezone.now() - timedelta(hours=30),
            join_code=other,
        )
        self.assertEqual(self.counts(), (0, 1, 1))

    def test_other_routes_do_not_hold_a_seat_of_this_code(self):
        other = self.code(code="DTOTHER01")
        Application.objects.filter(pk=self.first.pk).update(join_code=other)
        self.assertEqual(self.counts(), (0, 1, 1))

    def test_a_request_no_code_approved_confirms_nothing(self):
        plain = services.apply(self.person("seat-plain"))
        self.assertIsNone(join_codes.confirm_code_join(application=plain))
        self.assertEqual(self.counts(), (0, 2, 0))


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class IdentityTests(JoinCodeBase):
    def test_every_account_relation_is_classified(self):
        from accounts.identity_inventory import unclassified_account_relations

        self.assertEqual(unclassified_account_relations(), [])

    def test_erasing_the_account_leaves_an_anonymous_seat(self):
        from slack_access.join_code_approval import join_with_code

        application = join_with_code(self.person("erased-account"), code=CODE)
        join_codes.confirm_code_join(application=application)
        application.user.delete()
        use = SlackJoinCodeUse.objects.get()
        self.assertIsNone(use.application)
        self.assertEqual((use.state, use.code_id), ("joined", self.code_row.pk))
        row = SlackJoinCode.objects.with_counts().get(pk=self.code_row.pk)
        self.assertEqual((row.joined_count, row.reserved_count), (1, 0))


def roster_member(user):
    now = timezone.now()
    snapshot = RosterSnapshot.objects.create(
        workspace_id=WORKSPACE, captured_at=now, complete=True, is_baseline=True
    )
    member = Membership.objects.create(user=user, slack_user_id="USEATMEM1", present=True)
    RosterMember.objects.create(
        workspace_id=WORKSPACE,
        slack_user_id="USEATMEM1",
        membership=member,
        slack_state=RosterMember.SlackState.ACTIVE,
        baseline_validated=True,
        baseline_snapshot=snapshot,
        state_source="roster",
        state_recorded_at=now,
    )
    return member
