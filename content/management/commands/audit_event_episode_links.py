"""Fail when a published podcast event and its episode disagree (intake ee1c137d).

    manage.py audit_event_episode_links

Reads the published podcast events and the published episode catalogue and
prints one line per conflict (recording, guest or date) or missing card; exits
non-zero when there is any.  Runs against production data after a content
import, and against the test dataset in CI.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from content import podcast_hub
from content.podcast_content import ordered_podcasts


class Command(BaseCommand):
    help = "Check every published podcast event against the episode it recorded."

    def handle(self, *args, **options):
        events = podcast_hub._podcast_event_records()
        episodes = ordered_podcasts()
        problems = podcast_hub.audit_event_episode_links(events, episodes)
        for line in problems:
            self.stdout.write(line)
        self.stdout.write(
            f"{len(events)} podcast events, {len(episodes)} episodes, {len(problems)} problems"
        )
        if problems:
            raise CommandError("event/episode links disagree")
