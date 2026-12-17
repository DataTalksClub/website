"""The reviewed, inactive routing file that moves ``courses.datatalks.club`` onto this site.

Nothing here is installed by the application.  :func:`render_traefik_config` produces the text of
one Traefik file-provider file (the mechanism ``cmp-ratelimit.yml`` already uses, a hot
reload).  Installing it is the operator's switch; **deleting it is the whole rollback** --
Coolify's own routers (priority 110) then answer for the host again, which is CMP.

The design is an allowlist, not a blanket redirect.  The old host keeps pointing at CMP for
everything the file does not name, so the API, OAuth, the admin, in-flight confirmation links and
every cohort that has no native destination keep working untouched:

* ``/`` for GET/HEAD goes to the apex course catalogue, query kept;
* ``/accounts/settings/`` -- the preferences footer in every mailed deadline
  reminder -- goes to the apex account settings, sub-path and query kept,
  so old reminder links keep landing somewhere sensible after CMP is gone;
* the five cohorts the owner excluded on purpose (``SKIPPED_COHORTS``, decision D25) are pinned
  to CMP by an explicit router at a higher priority, and the renderer refuses to route one of
  them to this site however it is called -- they are live and paid, and have no served native
  destination yet;
* only the cohort, course-family, registration-campaign and Wrapped paths this database actually
  serves are migrated.

A migrated path reaches the site in one of two ways.  With ``website_service`` the proxy forwards
it to the site, which answers each with one permanent redirect (308 for a POST) to the canonical
page (``courses/views/course_aliases.py``).  Without ``website_service`` -- for a proxy that has
no route to the site, because the site runs on another host -- the proxy itself answers with one
permanent redirect (308 for a POST on Traefik 3.7) to the same path and query on the apex, where
the site gives its own redirect.  One hop more, and the proxy needs no route to the site.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from courses.services.cmp_content_import import SKIPPED_COHORTS

__all__ = ["CoursesHostRoutingError", "D25_EXCLUDED_COHORTS", "render_traefik_config"]

#: The cohorts that stay on CMP: live, paid, no native destination proven.
D25_EXCLUDED_COHORTS: frozenset[str] = frozenset(SKIPPED_COHORTS)

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
#: Registration-confirmation links already mailed carry CMP-issued tokens; they stay on CMP until
#: a native equivalent is proven, so they are never in the allowlist below.
_CMP_ONLY_REGISTER_SEGMENTS = frozenset({"confirm", "resend-confirmation", "fix-email"})

LEGACY_HOST = "courses.datatalks.club"


class CoursesHostRoutingError(ValueError):
    """The requested routing would break a rule this file exists to protect."""


def _checked(kind: str, slugs: Iterable[str]) -> list[str]:
    result = sorted(set(slugs))
    for slug in result:
        if not _SLUG.fullmatch(slug):
            raise CoursesHostRoutingError(f"{kind} slug {slug!r} is not a plain slug")
    return result


def _alternation(slugs: Iterable[str]) -> str:
    # Slugs are validated as [a-z0-9-], so nothing in them needs regex or YAML escaping.
    return "|".join(slugs)


def render_traefik_config(
    *,
    cohort_slugs: Iterable[str],
    family_slugs: Iterable[str],
    campaign_slugs: Iterable[str],
    cmp_service: str,
    website_service: str | None = None,
    apex_origin: str = "https://datatalks.club",
    wrapped: bool = True,
) -> str:
    cohorts = _checked("cohort", cohort_slugs)
    families = _checked("family", family_slugs)
    campaigns = _checked("campaign", campaign_slugs)

    routed = set(cohorts) | set(families)
    pinned = sorted(routed & D25_EXCLUDED_COHORTS)
    if pinned:
        raise CoursesHostRoutingError(
            f"{', '.join(pinned)} are D25 cohorts that stay on CMP; refusing to route them"
        )
    clash = sorted(set(campaigns) & _CMP_ONLY_REGISTER_SEGMENTS)
    if clash:
        raise CoursesHostRoutingError(f"{', '.join(clash)} are CMP-only registration paths")
    if not cohorts and not families and not campaigns:
        raise CoursesHostRoutingError("nothing to route: the allowlist is empty")
    services = [("cmp_service", cmp_service)]
    if website_service is not None:
        services.append(("website_service", website_service))
    for name, value in services:
        if not value or any(ch in value for ch in " \n\"'`"):
            raise CoursesHostRoutingError(f"{name} must be a Traefik service name")

    host = f"Host(`{LEGACY_HOST}`)"
    apex = apex_origin.rstrip("/")
    migrated = [f"/({_alternation([*cohorts, *families])})(/.*)?"] if (cohorts or families) else []
    if campaigns:
        migrated.append(f"/register/({_alternation(campaigns)})(/.*)?")
    if wrapped:
        migrated.append("/wrapped(/.*)?")
    migrated_regex = "^(" + "|".join(migrated) + ")$"
    pin_regex = f"^/({_alternation(sorted(D25_EXCLUDED_COHORTS))})(/.*)?$"
    root_pattern = f"^https://{re.escape(LEGACY_HOST)}/?(\\?.*)?$"
    settings_pattern = f"^https://{re.escape(LEGACY_HOST)}/accounts/settings(/.*)?(\\?.*)?$"
    settings_rule = "^/accounts/settings(/.*)?$"

    if website_service is None:
        # The proxy cannot forward to the site: keep the path and query, change only the host,
        # and let the apex answer with its own redirect to the canonical page.
        migrated_service = "noop@internal"
        migrated_middlewares = "      middlewares: [courses-migrated-to-apex]\n"
        migrated_middleware = (
            "\n    courses-migrated-to-apex:\n"
            "      redirectRegex:\n"
            f"        regex: '^https://{re.escape(LEGACY_HOST)}/(.*)$'\n"
            f"        replacement: '{apex}/${{1}}'\n"
            "        permanent: true\n"
        )
    else:
        migrated_service = website_service
        migrated_middlewares = ""
        migrated_middleware = ""

    return f"""# courses.datatalks.club -> website.
# Generated by `scripts/render_courses_host_routing.py`.
# INACTIVE until installed at /data/coolify/proxy/dynamic/courses-host-website.yml
# in the Coolify proxy that answers for this host
# (Traefik watches that directory: install = hot reload). ROLLBACK = delete the file.
# Everything not matched below keeps going to CMP through Coolify's own routers (priority 110):
# /api/, /accounts/ except /accounts/settings/ (OAuth stays), /admin/,
# /register/confirm|resend-confirmation|fix-email, unknown paths.
http:
  middlewares:
    courses-root-to-apex-catalogue:
      redirectRegex:
        regex: '{root_pattern}'
        replacement: '{apex}/courses${{1}}'
        permanent: true
    courses-accounts-settings-to-apex:
      redirectRegex:
        regex: '{settings_pattern}'
        replacement: '{apex}/accounts/settings${{1}}${{2}}'
        permanent: true
{migrated_middleware}
  routers:
    # D25: five live cohorts with no native destination yet. Pinned to CMP, above everything.
    courses-d25-stay-on-cmp:
      entryPoints: [https]
      rule: '{host} && PathRegexp(`{pin_regex}`)'
      service: {cmp_service}
      priority: 400
      tls:
        certResolver: letsencrypt

    courses-root-to-apex:
      entryPoints: [https]
      rule: '{host} && Path(`/`) && (Method(`GET`) || Method(`HEAD`))'
      service: noop@internal
      middlewares: [courses-root-to-apex-catalogue]
      priority: 300
      tls:
        certResolver: letsencrypt

    # Mailed reminder footers point at /accounts/settings/ on the old host.
    # CMP is gone, so the proxy answers those for every method with one
    # permanent redirect to the apex settings page (sub-path and query kept).
    courses-accounts-settings-to-apex:
      entryPoints: [https]
      rule: '{host} && PathRegexp(`{settings_rule}`)'
      service: noop@internal
      middlewares: [courses-accounts-settings-to-apex]
      priority: 295
      tls:
        certResolver: letsencrypt

    courses-migrated-to-website:
      entryPoints: [https]
      rule: '{host} && PathRegexp(`{migrated_regex}`)'
      service: {migrated_service}
{migrated_middlewares}      priority: 290
      tls:
        certResolver: letsencrypt
"""
