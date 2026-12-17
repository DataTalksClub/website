#!/usr/bin/env python3
"""Print the inactive Traefik file that routes migrated ``courses.datatalks.club`` paths here.

Read-only: reads cohort, family and registration-campaign slugs from the selected database and
writes text to stdout. It changes nothing and installs nothing; see
``courses/services/courses_host_routing.py`` and ``_docs/runbooks/phase2-courses-cutover.md``.

    uv run --frozen python scripts/render_courses_host_routing.py \\
        --database .tmp/local.sqlite3 --website-service <traefik-service>@docker

Omit ``--website-service`` for a proxy that has no route to the site: the migrated paths are
then answered with a permanent redirect to the same path and query on the apex.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

# The stable name Coolify gave CMP's public service (see cmp-ratelimit.yml on contabo-a).
DEFAULT_CMP_SERVICE = "https-0-9gqubsq4lxubaxm27v1mtq9uv3-web-2567@docker"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_target_arguments(parser)
    parser.add_argument(
        "--website-service",
        help="Traefik service of the site, when the proxy can reach it; omitted: redirect to apex",
    )
    parser.add_argument("--cmp-service", default=DEFAULT_CMP_SERVICE)
    parser.add_argument("--apex-origin", default="https://datatalks.club")
    args = parser.parse_args(argv)
    configure_target(parser, args)

    from courses.models import Cohort, Course, RegistrationCampaign
    from courses.services.courses_host_routing import D25_EXCLUDED_COHORTS, render_traefik_config
    from courses.views.course_aliases import LEGACY_COHORT_SLUG_ALIASES, LEGACY_COURSE_SLUG_ALIASES

    cohorts = set(Cohort.objects.filter(visible=True).values_list("slug", flat=True))
    families = set(Course.objects.filter(visible=True).values_list("slug", flat=True))
    cohorts -= D25_EXCLUDED_COHORTS
    families -= D25_EXCLUDED_COHORTS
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
                .exclude(current_course__slug__in=D25_EXCLUDED_COHORTS)
                .values_list("slug", flat=True)
            ),
            cmp_service=args.cmp_service,
            website_service=args.website_service,
            apex_origin=args.apex_origin,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
