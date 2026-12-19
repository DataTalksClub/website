"""Mail one operator-written notice to everyone who submitted the named coursework.

For a correction after a coursework mistake (first use: the late Midterm
Project, Homework 8 and Homework 9 scores of ML Zoomcamp 2026, 18 Dec 2026).
The audience is every learner with a submission for any of the named
homeworks or projects of one cohort, one mail per address, under the same
recipient rule as the score mail (``_submission_mail_recipients``: active
accounts that keep homework and project submission emails on). The batch goes
to Relay in one ``submit_transient_list`` request with the
``service_announcement`` template and the ``submission-results`` category, so
Relay applies unsubscribes, bounces and complaints and a replay of the same
``--idempotency-key`` mails nobody twice.

The subject and the Markdown body are arguments: no notice text lives in the
repository. The template adds "Hi <name>," above the body and the sign-off
below it.

Dry-run by default. Output is aggregate counts only: no emails or names.
Run it through ``deploy/oneoff.sh`` (never ``docker exec`` in web), with the
body file as an ``--input``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from core.mail_context import greeting_name, site_name
from core.mail_required import checked_batch_context
from course_management.mail_payloads import normalized_email, normalized_user_email
from course_management.relay_campaigns import get_transient_batch, submit_transient_list
from courses.models import Cohort, Homework, Project
from courses.package_notifications import (
    SUBMISSION_RESULTS_CATEGORY,
    _submission_mail_recipients,
)

TEMPLATE_KEY = "service_announcement"
TEST_KEY_SUFFIX = ":test"


def announcement_members(cohort, homework_slugs, project_slugs) -> list[dict]:
    """One member per address across the named items, greeted by the account's name."""

    querysets: list[Any] = []
    for slug in homework_slugs:
        homework = Homework.objects.filter(course=cohort, slug=slug).first()
        if homework is None:
            raise CommandError(f"no homework {slug} in {cohort.slug}")
        querysets.append(homework.submission_set.select_related("student"))
    for slug in project_slugs:
        project = Project.objects.filter(course=cohort, slug=slug).first()
        if project is None:
            raise CommandError(f"no project {slug} in {cohort.slug}")
        querysets.append(project.projectsubmission_set.select_related("student"))

    students: dict[str, Any] = {}
    for submissions in querysets:
        for submission in _submission_mail_recipients(submissions):
            email = normalized_user_email(submission.student)
            if email:
                students.setdefault(email, submission.student)
    return [
        {
            "source_object_key": f"user-{student.pk}",
            "email": email,
            "metadata": {"user_name": greeting_name(student)},
        }
        for email, student in sorted(students.items(), key=lambda item: item[1].pk)
    ]


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--cohort", required=True, help="Cohort slug, e.g. ml-zoomcamp-2026.")
        parser.add_argument("--homework", action="append", default=[], metavar="SLUG")
        parser.add_argument("--project", action="append", default=[], metavar="SLUG")
        parser.add_argument("--subject", help="The mail subject.")
        parser.add_argument("--body-file", help="Markdown body, without greeting and sign-off.")
        parser.add_argument("--list-key", help="Relay transient list key.")
        parser.add_argument("--idempotency-key", help="Relay batch key; a replay mails no one.")
        parser.add_argument("--template-version", type=int, help="Pin a published version.")
        parser.add_argument("--send", action="store_true", help="Submit (default: dry-run).")
        parser.add_argument(
            "--only-email",
            metavar="ADDRESS",
            help="Mail this one address only, under the batch key plus ':test'.",
        )
        parser.add_argument(
            "--verify", action="store_true", help="Print Relay's counts for the batch key."
        )

    def handle(self, *args, **options):
        if options["verify"]:
            return self._verify(options)
        cohort = Cohort.objects.filter(slug=options["cohort"]).first()
        if cohort is None:
            raise CommandError(f"no cohort {options['cohort']}")
        if not options["homework"] and not options["project"]:
            raise CommandError("name at least one --homework or --project")
        members = announcement_members(cohort, options["homework"], options["project"])
        self.stdout.write(f"recipients (one per address): {len(members)}")

        key = options["idempotency_key"] or ""
        if options["only_email"]:
            address = normalized_email(options["only_email"])
            if not address:
                raise CommandError("--only-email needs an address")
            # The recipient is replaced, not added: nobody else is in the request.
            account = get_user_model().objects.filter(email__iexact=address).first()
            members = [
                {
                    "source_object_key": "test-recipient",
                    "email": address,
                    "metadata": {"user_name": greeting_name(account)},
                }
            ]
            key = f"{key}{TEST_KEY_SUFFIX}"
            self.stdout.write("test recipient only: 1")
        if not options["send"]:
            self.stdout.write("dry-run: nothing submitted (pass --send)")
            return
        for name in ("subject", "body_file", "list_key", "idempotency_key"):
            if not options[name]:
                raise CommandError(f"--{name.replace('_', '-')} is required with --send")
        subject = options["subject"].strip()
        body = Path(options["body_file"]).read_text(encoding="utf-8").strip()
        if not subject or not body:
            raise CommandError("the subject and the body must not be empty")
        if not members:
            self.stdout.write("no recipients: nothing submitted")
            return
        result = submit_transient_list(
            list_key=options["list_key"],
            name=subject,
            template_key=TEMPLATE_KEY,
            idempotency_key=key,
            context=checked_batch_context(
                TEMPLATE_KEY, {"subject": subject, "body": body, "site_name": site_name()}, members
            ),
            members=members,
            category=SUBMISSION_RESULTS_CATEGORY,
            template_version=options["template_version"],
        )
        self.stdout.write(f"submitted batch {key}")
        for name in (
            "template_version",
            "created_count",
            "enqueued_count",
            "skipped_count",
            "idempotent_replay_count",
        ):
            self.stdout.write(f"{name}: {result.get(name)}")

    def _verify(self, options) -> None:
        if not options["idempotency_key"]:
            raise CommandError("--idempotency-key is required with --verify")
        key = options["idempotency_key"]
        if options["only_email"]:
            key = f"{key}{TEST_KEY_SUFFIX}"
        batch = get_transient_batch(key)
        self.stdout.write(f"batch {key}")
        for name, value in sorted(batch.items()):
            if isinstance(value, (int, str)) and name != "idempotency_key":
                self.stdout.write(f"{name}: {value}")
            elif isinstance(value, dict):
                counts = {k: v for k, v in value.items() if isinstance(v, int)}
                self.stdout.write(f"{name}: {counts}")
