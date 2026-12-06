"""Flag project submissions whose repository link is not a GitHub repository.

Port of CMP 031b292/db90301. CMP flagged existing rows in a data
migration; here migrations stay schema-only, so run this command after
deploying (and after a CMP history import) to set or clear the flag.
"""

from django.core.management.base import BaseCommand

from courses.models.project import ProjectSubmission
from courses.validators.github_repository import is_github_repository_url


class Command(BaseCommand):
    help = (
        "Flag project submissions whose repository link is not a GitHub "
        "repository URL. Never deletes anything."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        bad_ids = []
        submissions = ProjectSubmission.objects.only("id", "github_link")
        for submission in submissions.iterator(chunk_size=1000):
            if not is_github_repository_url(submission.github_link):
                bad_ids.append(submission.id)

        if not dry_run:
            ProjectSubmission.objects.filter(id__in=bad_ids).update(
                invalid_repository_flagged=True
            )
            ProjectSubmission.objects.exclude(id__in=bad_ids).filter(
                invalid_repository_flagged=True
            ).update(invalid_repository_flagged=False)

        # Ids only: a submission id identifies no person.
        self.stdout.write(
            f"{'Would flag' if dry_run else 'Flagged'} {len(bad_ids)} "
            f"submission(s): {bad_ids}"
        )
