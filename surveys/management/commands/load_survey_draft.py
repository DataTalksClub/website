"""Load a reviewed survey definition into a Studio draft, without publishing it.

The definition lives outside the repository (``~/prod/community-surveys/``) and
reaches the production container on stdin, the way the runbook runs every other
in-container step::

    ssh contabo-a 'sudo docker exec -i <production-web> python manage.py \\
        load_survey_draft --slug community-survey-2026 --edition 2026 \\
        --title "DataTalks.Club community survey 2026" -' \\
        < ~/prod/community-surveys/draft-2026-definition.json

Dry-run is the default; ``--apply`` writes (and ``--allow-production-write`` on
production). The report is counts and a status code, never question text or
answers. It only ever writes ``Survey.draft_definition`` of a survey that is still
a draft with no published version, so nothing becomes public and no response can
be collected. A draft staff already changed in Studio is kept unless
``--replace-draft`` is given.
"""

import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from surveys.definition import validate_definition
from surveys.models import COMMUNITY_SERIES as SERIES
from surveys.models import Survey


class Command(BaseCommand):
    help = "Load a survey definition (JSON file or - for stdin) into an unpublished Studio draft."

    def add_arguments(self, parser):
        parser.add_argument("source", help="Path to the definition JSON, or - for stdin.")
        parser.add_argument("--slug", required=True)
        parser.add_argument("--title", required=True)
        parser.add_argument("--edition", default="")
        parser.add_argument("--series", default=SERIES)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--allow-production-write", action="store_true")
        parser.add_argument(
            "--replace-draft",
            action="store_true",
            help="Overwrite a draft that differs from the source (staff edits are lost).",
        )

    def handle(self, *args, **options):
        apply = options["apply"]
        if apply and settings.ENVIRONMENT == "production" and not options["allow_production_write"]:
            raise CommandError("Production writes require --allow-production-write")
        definition = self._read(options["source"])
        problems = validate_definition(definition)
        if problems:
            raise CommandError(
                f"definition_invalid: {len(problems)} problem(s); first: {problems[0]}"
            )
        with transaction.atomic():
            survey = Survey.objects.select_for_update().filter(slug=options["slug"]).first()
            outcome = self._plan(survey, definition, options["replace_draft"])
            if apply and outcome in ("create", "fill_empty_draft", "replace_draft"):
                if survey is None:
                    survey = Survey.objects.create(
                        slug=options["slug"],
                        title=options["title"].strip(),
                        series=options["series"],
                        edition=options["edition"],
                        status=Survey.Status.DRAFT,
                        draft_definition=definition,
                    )
                else:
                    survey.draft_definition = definition
                    survey.save(update_fields=["draft_definition", "updated_at"])
                survey.refresh_from_db()
                if survey.draft_definition != definition or survey.status != Survey.Status.DRAFT:
                    raise CommandError("readback_failed")
        report = {
            "slug": options["slug"],
            "outcome": outcome,
            "applied": bool(apply and outcome in ("create", "fill_empty_draft", "replace_draft")),
            "questions": len(definition["questions"]),
            "status": Survey.Status.DRAFT.value,
        }
        self.stdout.write(json.dumps(report, sort_keys=True))

    def _read(self, source):
        try:
            text = sys.stdin.read() if source == "-" else open(source, encoding="utf-8").read()
            return json.loads(text)
        except (OSError, ValueError):
            raise CommandError("source_unreadable") from None

    def _plan(self, survey, definition, replace):
        if survey is None:
            return "create"
        if survey.status != Survey.Status.DRAFT or survey.versions.exists():
            raise CommandError("survey_already_published: refusing to touch a published survey")
        if survey.draft_definition == definition:
            return "unchanged"
        if not survey.draft_definition:
            return "fill_empty_draft"
        if replace:
            return "replace_draft"
        return "kept_staff_edits"
