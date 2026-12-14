from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from slack_access.models import (
    Application,
    Decision,
    JoinFlowAppeal,
    MemberJoinEvent,
    Membership,
    MonitorState,
)


class VouchKeyCleanupTests(TestCase):
    def test_only_inactive_keys_are_removed_and_the_decision_is_preserved(self):
        def application(name, **fields):
            user = get_user_model().objects.create_user(username=name)
            return Application.objects.create(user=user, **fields)

        def appeal(name, *, state=JoinFlowAppeal.State.OPEN, member_suspension="join_flow"):
            slack_user_id = f"U{name.upper()}"
            Membership.objects.create(slack_user_id=slack_user_id, suspension=member_suspension)
            app = application(name, state=Application.State.BANNED, suspension="join_flow")
            join = MemberJoinEvent.objects.create(
                event_id=f"Ev{name}",
                workspace_id="T0000001",
                slack_user_id=slack_user_id,
                event_time=timezone.now(),
                classification=MemberJoinEvent.Classification.OUTSIDE_FLOW,
                reason="synthetic",
                intended_action=MemberJoinEvent.IntendedAction.MODERATOR_BAN,
                enforcement=MemberJoinEvent.Enforcement.ENQUEUED,
                suspension=MemberJoinEvent.Suspension.SUSPENDED,
            )
            JoinFlowAppeal.objects.create(application=app, join=join, state=state)
            return app

        sponsor = Membership.objects.create(slack_user_id="USPONSOR")
        live = [application("pending"), appeal("open")]
        finished = application("approved", state=Application.State.APPROVED, sponsor=sponsor)
        decision = Decision.objects.create(application=finished, action="vouch")
        inactive = [
            finished,
            application("sponsored", sponsor=sponsor),
            application("observed-join", joined_at=timezone.now()),
            application("rejected", state=Application.State.REJECTED),
            application("banned", state=Application.State.BANNED, suspension="abuse"),
            appeal("declined", state=JoinFlowAppeal.State.DECLINED),
            appeal("superseded", member_suspension="abuse"),
        ]
        live_keys = [app.vouch_key for app in live]
        monitor_timestamp = timezone.now()
        MonitorState.objects.update_or_create(
            key="graph", defaults={"last_success_at": monitor_timestamp}
        )
        migration = import_module("slack_access.migrations.0016_retire_inactive_vouch_keys")
        migration.retire_inactive_vouch_keys(apps, SimpleNamespace(connection=connection))
        migration.retire_inactive_vouch_keys(apps, SimpleNamespace(connection=connection))

        for app, key in zip(live, live_keys, strict=True):
            app.refresh_from_db()
            self.assertEqual(app.vouch_key, key)
        for app in inactive:
            app.refresh_from_db()
            self.assertIsNone(app.vouch_key)
        self.assertEqual(MonitorState.objects.get(key="graph").last_success_at, monitor_timestamp)
        self.assertEqual(finished.sponsor_id, sponsor.pk)
        self.assertEqual(finished.state, Application.State.APPROVED)
        self.assertTrue(Decision.objects.filter(pk=decision.pk, action="vouch").exists())
