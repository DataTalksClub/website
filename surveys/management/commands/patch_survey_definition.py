"""Publish reviewed question patches to a live survey as a new version.

The patch files live outside the repository (``~/prod/community-surveys/``) and
reach a one-off production container as read-only inputs::

    deploy/oneoff.sh run --name survey-patch-2026 \\
        --input ~/prod/community-surveys/patches-20261212/a.json ... \\
        -- python manage.py patch_survey_definition --slug community-survey-2026 \\
           /oneoff/input/a.json ... [--apply --allow-production-write]

The change is data-preserving by construction.  It never edits or deletes a
published version, a response, an edit link, an account link or a profile
mapping: it writes the patched definition as the draft and publishes it as the
next version (``services.publish``), so every earlier response stays on the
version it answered, in the shape it was asked.  The survey's status (open or
closed) is kept, and the publish is refused unless the draft is exactly the live
definition (no unpublished staff edits are lost or leaked).

Dry-run is the default.  The report is counts and condition codes, never
question text or answers: ``patch_conflict`` (the live definition no longer
matches what a patch expects), ``patch_unsupported``, ``draft_differs_from_live``,
``definition_invalid``, ``survey_not_published``, ``edition_mismatch``.
"""

import hashlib
import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count

from surveys import services
from surveys.definition import resolve_definition, validate_definition
from surveys.definition_patch import ALREADY_APPLIED, APPLIED, PatchError, apply_patch
from surveys.models import Survey, SurveyResponse


def _digest(definition) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()[:16]


class Command(BaseCommand):
    help = "Apply reviewed question patches (JSON files) to a live survey as a new version."

    def add_arguments(self, parser):
        parser.add_argument("patches", nargs="+", help="Patch JSON files, applied in order.")
        parser.add_argument("--slug", required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--allow-production-write", action="store_true")

    def handle(self, *args, **options):
        apply = options["apply"]
        if apply and settings.ENVIRONMENT == "production" and not options["allow_production_write"]:
            raise CommandError("Production writes require --allow-production-write")
        patches = [self._read(path) for path in options["patches"]]
        with transaction.atomic():
            survey = Survey.objects.select_for_update().filter(slug=options["slug"]).first()
            if survey is None or survey.live_version is None:
                raise CommandError("survey_not_published")
            for patch in patches:
                if patch.get("survey") != survey.slug or (
                    patch.get("edition") not in (None, survey.edition)
                ):
                    raise CommandError("edition_mismatch")
            live = survey.live_version
            if resolve_definition(survey.draft_definition) != live.definition:
                raise CommandError("draft_differs_from_live")
            definition, statuses = survey.draft_definition, []
            try:
                for patch in patches:
                    definition, applied = apply_patch(definition, patch)
                    statuses.extend(applied)
            except PatchError as error:
                raise CommandError(error.code) from None
            problems = validate_definition(definition)
            if problems:
                raise CommandError(f"definition_invalid: {len(problems)} problem(s)")
            changed = APPLIED in statuses
            before = self._snapshot(survey)
            published = None
            if apply and changed:
                status = survey.status
                services.save_draft(survey, definition)
                published = services.publish(survey)
                # publish() opens the survey on its own row; put the status back.
                Survey.objects.filter(pk=survey.pk).update(status=status)
                # The queryset update bypasses save() signals; retire the take
                # payload publish() cached under the open status explicitly.
                services.invalidate_take_cache(survey.slug)
                self._verify(survey, before, published)
        self.stdout.write(
            json.dumps(
                {
                    "slug": options["slug"],
                    "outcome": "unchanged"
                    if not changed
                    else ("published" if apply else "would_publish"),
                    "operations": len(statuses),
                    "applied": statuses.count(APPLIED),
                    "already_applied": statuses.count(ALREADY_APPLIED),
                    "questions": len(definition["questions"]),
                    "live_version": (published or live).number,
                    "responses": before["responses"],
                },
                sort_keys=True,
            )
        )

    def _read(self, path):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            raise CommandError("source_unreadable") from None
        if not isinstance(data, dict):
            raise CommandError("patch_unsupported")
        return data

    def _snapshot(self, survey):
        return {
            "status": survey.status,
            "responses": SurveyResponse.objects.filter(version__survey=survey).count(),
            "by_version": {
                row["version__number"]: row["n"]
                for row in SurveyResponse.objects.filter(version__survey=survey)
                .values("version__number")
                .annotate(n=Count("id"))
            },
            "versions": {
                version.number: _digest(version.definition) for version in survey.versions.all()
            },
        }

    def _verify(self, survey, before, published):
        """Read back: earlier versions unchanged, no response lost, the status kept.

        Counts may only grow: a visitor submitting while this runs adds a row on the
        version they were shown, and that is not a failure.
        """

        survey.refresh_from_db()
        after = self._snapshot(survey)
        untouched = {n: d for n, d in after["versions"].items() if n != published.number}
        grew = all(
            after["by_version"].get(number, 0) >= count
            for number, count in before["by_version"].items()
        )
        if (
            untouched != before["versions"]
            or not grew
            or after["status"] != before["status"]
            or published.number != max(before["versions"]) + 1
        ):
            raise CommandError("readback_failed")
