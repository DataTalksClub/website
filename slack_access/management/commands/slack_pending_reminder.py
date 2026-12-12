"""Preview or submit the one-time Slack pending applicant follow-up.

Without ``--enqueue`` nothing reaches Relay: the command only prints aggregate
counts, and is safe to run against production at any time. ``--enqueue``
submits the owner-approved batch to Relay in one transient-list request;
Relay then owns delivery and status.
"""

import json
import os
import re

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from course_management.relay_campaigns import RelayCampaignError
from slack_access.pending_reminder import BatchChanged, cancel, enqueue, readback, snapshot

#: The one switch that can queue the batch: the digest of the dry run the owner
#: approved, present in this process's environment and nowhere else.
APPROVAL_ENV = "SLACK_PENDING_REMINDER_OWNER_APPROVED_BATCH"

DIGEST = re.compile(r"[0-9a-f]{64}")


class Command(BaseCommand):
    help = "Preview or submit the one-time Slack pending applicant follow-up."

    def add_arguments(self, parser):
        parser.add_argument(
            "--cutoff", help="Accounted-through ISO 8601 timestamp with an offset, in the past."
        )
        parser.add_argument(
            "--enqueue",
            action="store_true",
            help="Submit the owner-approved batch to Relay in one request.",
        )
        parser.add_argument(
            "--readback",
            action="store_true",
            help="Print Relay's aggregate counts for the approved batch.",
        )
        parser.add_argument(
            "--cancel",
            action="store_true",
            help="Withdraw every message of the approved batch Relay has not started sending.",
        )

    def handle(self, *args, **options):
        if options["readback"] or options["cancel"]:
            if options["enqueue"] or (options["readback"] and options["cancel"]):
                raise CommandError("Use one of --enqueue, --readback or --cancel.")
            action = cancel if options["cancel"] else readback
            try:
                self.stdout.write(json.dumps(action(self._approved_digest())))
            except RelayCampaignError as error:
                raise CommandError(str(error)) from None
            return
        if not options["cutoff"]:
            raise CommandError("--cutoff is required (the timestamp the dry run used).")
        try:
            cutoff = parse_datetime(options["cutoff"])
        except ValueError:
            cutoff = None
        if cutoff is None or timezone.is_naive(cutoff) or cutoff > timezone.now():
            raise CommandError("--cutoff must be an ISO 8601 timestamp with an offset in the past.")
        try:
            if options["enqueue"]:
                self.stdout.write(json.dumps(enqueue(cutoff, self._approved_digest())))
                return
            batch = snapshot(cutoff)
        except (BatchChanged, RelayCampaignError) as error:
            raise CommandError(str(error)) from None
        self.stdout.write(
            json.dumps(
                {
                    "eligible": len(batch.public_ids),
                    "batch_digest": batch.approval_digest,
                    "copy_sha256": batch.copy_sha256,
                    "template_version": batch.template_version,
                }
            )
        )

    def _approved_digest(self):
        approved = os.environ.get(APPROVAL_ENV, "").strip().strip("\"'").lower()
        if not approved:
            raise CommandError("An owner-approved batch digest is required to enqueue.")
        if not DIGEST.fullmatch(approved):
            raise CommandError("The approved batch digest must be 64 hexadecimal characters.")
        return approved
