#!/usr/bin/env python3
"""Render the retired courses hostname's redirect file from the course inventory.

See _docs/runbooks/phase2-courses-cutover.md for installation and rollback.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import configure_target  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database", type=Path, help="local SQLite snapshot")
    source.add_argument(
        "--runtime-database", action="store_true", help="use the configured Django runtime database"
    )
    parser.add_argument("--apex-origin", default="https://datatalks.club")
    args = parser.parse_args(argv)
    if args.runtime_database:
        import django

        django.setup()
    else:
        configure_target(parser, args)

    from courses.models import Cohort, Course, RegistrationCampaign
    from courses.services.cmp_content_import import SKIPPED_COHORTS
    from courses.services.courses_host_routing import render_traefik_config
    from courses.views.course_aliases import LEGACY_COHORT_SLUG_ALIASES, LEGACY_COURSE_SLUG_ALIASES

    cohorts = set(Cohort.objects.filter(visible=True).values_list("slug", flat=True))
    families = set(Course.objects.filter(visible=True).values_list("slug", flat=True))
    cohort_aliases = {
        source for source, target in LEGACY_COHORT_SLUG_ALIASES.items() if target in cohorts
    }
    family_aliases = {
        source for source, target in LEGACY_COURSE_SLUG_ALIASES.items() if target in families
    }
    sys.stdout.write(
        render_traefik_config(
            cohort_slugs=cohorts | cohort_aliases,
            family_slugs=families | family_aliases,
            campaign_slugs=(
                RegistrationCampaign.objects.filter(is_active=True)
                .exclude(current_course__slug__in=SKIPPED_COHORTS)
                .values_list("slug", flat=True)
            ),
            apex_origin=args.apex_origin,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
