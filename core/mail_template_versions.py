"""Which Relay catalog version a new DTC delivery pins.

The repository's ``email_templates/`` file is the starting copy of each
purpose; the deploy's ``import_mail_templates`` publishes it and records the
version Relay assigned as the row's ``source_version``. An operator may then
edit and publish the same template with the Relay CLI, without a website or
Relay release. Such a version is pinned for new deliveries when its required
context asks only for names the site's send already provides: the repository
template's ``required_context``. A version that needs anything more would
fail every send's validation, so it is skipped and reported, and new sends
keep the newest compatible version.

Nothing here touches a delivery that already exists: ``community_base.mail``
stores the pinned version on the delivery at enqueue, and its retries and
idempotent replays render exactly that immutable Relay version.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from core.mail_templates import MailTemplate, load_templates

logger = logging.getLogger(__name__)


def context_names(required_context: Iterable | None) -> frozenset[str]:
    """Names in a Relay ``required_context`` (plain names or name/description objects)."""

    names = set()
    for item in required_context or ():
        if isinstance(item, Mapping):
            item = item.get("name")
        if isinstance(item, str) and item:
            names.add(item)
    return frozenset(names)


def missing_context(version: Mapping, template: MailTemplate) -> frozenset[str]:
    """Required names of ``version`` that the site's send for ``template`` does not provide."""

    return context_names(version.get("required_context")) - set(template.required_context)


def newest_compatible(versions: Iterable[Mapping], template: MailTemplate, floor: int) -> int:
    """The newest published version at or above ``floor`` the site can send.

    ``floor`` is the version carrying the shipped repository copy; it is
    always sendable, and nothing older is ever pinned, so a repository
    change retires every CLI edit made on top of the previous copy.
    """

    numbered = [version for version in versions if isinstance(version.get("version"), int)]
    for version in sorted(numbered, key=lambda version: version["version"], reverse=True):
        number = version["version"]
        if number <= floor:
            break
        missing = missing_context(version, template)
        if not missing:
            return number
        logger.warning(
            "mail_template_version_incompatible key=%s version=%s missing=%s",
            template.key,
            number,
            ",".join(sorted(missing)),
        )
    return floor


@dataclass(frozen=True)
class PinChange:
    key: str
    previous: int
    version: int
    source_version: int


def refresh_published_versions(client) -> list[PinChange]:
    """Move each purpose's pin to its newest compatible published Relay version.

    Reads Relay only (one catalog listing, plus a version history for a
    purpose whose latest version differs from its pin). A row is refreshed
    only when it records the shipped file's own digest: otherwise the
    deploy's import has not mirrored this code's copy yet (or an older image
    is running) and owns the row.
    """

    from core.models import MailTemplatePublication

    templates = {template.key: template for template in load_templates()}
    latest = {row["key"]: row.get("latest_version") for row in client.templates()}
    changes = []
    for row in MailTemplatePublication.objects.filter(key__in=templates):
        template = templates[row.key]
        newest = latest.get(row.key)
        if (
            row.source_version is None
            or row.source_digest != template.source_digest()
            or not isinstance(newest, int)
            or newest < row.source_version
            or newest == row.version
        ):
            continue
        pin = newest_compatible(client.template_versions(row.key), template, row.source_version)
        if pin == row.version:
            continue
        with transaction.atomic():
            # Compare-and-set: a deploy import that recorded a new source
            # meanwhile wins, and this run leaves the row alone.
            updated = MailTemplatePublication.objects.filter(
                pk=row.pk,
                version=row.version,
                source_digest=row.source_digest,
                source_version=row.source_version,
            ).update(version=pin, updated_at=timezone.now())
        if updated:
            changes.append(PinChange(row.key, row.version, pin, row.source_version))
            logger.info(
                "mail_template_version_pinned key=%s previous=%s version=%s source_version=%s",
                row.key,
                row.version,
                pin,
                row.source_version,
            )
    if changes:
        from core.ttl_cache import invalidate_ttl_caches_for_model

        invalidate_ttl_caches_for_model(MailTemplatePublication)
    return changes
