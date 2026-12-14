from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from slack_access.management.commands.clear_inactive_vouch_keys import stale_vouch_keys
from slack_access.models import Application


class ClearInactiveVouchKeysTests(TestCase):
    def test_stale_scope_keeps_only_live_links(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        pending = User.objects.create(username="pending")
        Application.objects.create(user=pending)
        live_key = Application.objects.get(user=pending).vouch_key
        self.assertIsNotNone(live_key)

        stale_user = User.objects.create(username="stale")
        stale = Application.objects.create(user=stale_user, state=Application.State.REJECTED)
        self.assertIsNotNone(stale.vouch_key)

        out = StringIO()
        call_command("clear_inactive_vouch_keys", dry_run=True, stdout=out)
        self.assertIn("Would clear 1", out.getvalue())
        self.assertEqual(stale_vouch_keys().count(), 1)

        out = StringIO()
        call_command("clear_inactive_vouch_keys", stdout=out)
        self.assertIn("Cleared 1", out.getvalue())
        stale.refresh_from_db()
        self.assertIsNone(stale.vouch_key)
        pending_app = Application.objects.get(user=pending)
        self.assertEqual(pending_app.vouch_key, live_key)
