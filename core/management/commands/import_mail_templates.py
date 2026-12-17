"""Mirror ``email_templates/`` into the Relay catalog (D1.2a).

Runs in the deploy's migration task after ``sync_relay_schedules``. A purpose
is published (draft upserted, new version) only when its repository file
changed since the last mirror, or Relay does not carry it yet. A deploy whose
file is unchanged publishes nothing and leaves Relay's draft and versions
alone, so a body edited and published with the Relay CLI survives it.

It then records, per purpose (``core.MailTemplatePublication``), the version
carrying the repository copy (``source_version``) and the version new
deliveries pin: the newest published version at or above it whose required
context the site's send provides (``core.mail_template_versions``). Between
deploys the worker's ``core.mail-template-versions`` schedule does the same
refresh, so a CLI publish takes effect without any release.

``--restore KEY`` republishes the repository copy of a purpose: the
supported way back from a CLI edit to the shipped text.
"""

from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand, CommandError

from core import mail_templates
from core.mail_template_versions import newest_compatible
from core.models import MailTemplatePublication


def relay_client():
    from community_base.mail.relay import configured_client

    return configured_client()


class Command(BaseCommand):
    help = "Mirror email_templates/ into the Relay template catalog"
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report the mirror actions without contacting Relay",
        )
        parser.add_argument(
            "--restore",
            action="append",
            default=[],
            metavar="KEY",
            help=(
                "Republish the repository copy of this purpose over any Relay CLI edit (repeatable)"
            ),
        )

    def handle(self, *args, **options):
        templates = mail_templates.load_templates()
        if not templates:
            self.stderr.write("no templates found in MAIL_TEMPLATE_DIR")
            return
        keys = tuple(template.key for template in templates)
        restore = set(options["restore"])
        unknown = sorted(restore - set(keys))
        if unknown:
            raise CommandError("no repository template for: " + ", ".join(unknown))

        if options["dry_run"]:
            for template in templates:
                context = ", ".join(template.required_context) or "none"
                self.stdout.write(f"would mirror: {template.key} (context: {context})")
            return

        client = relay_client()
        remote = {template["key"]: template for template in client.templates()}
        rows = {row.key: row for row in MailTemplatePublication.objects.filter(key__in=keys)}
        history = _VersionHistory(client)
        history.prefetch(
            template.key
            for template in templates
            if template.key not in restore
            and _needs_history(rows.get(template.key), remote.get(template.key), template)
        )

        floors: dict[str, int] = {}
        any_published = False
        for template in templates:
            key = template.key
            floor = None
            if key not in restore:
                floor = _unchanged_source(rows.get(key), remote.get(key), template, history.get)
            if floor is not None:
                floors[key] = floor
                self.stdout.write(f"unchanged: {key}")
                continue
            client.put_template(key, template.draft())
            published = client.publish_template(key)
            floors[key] = published["version"]
            history.forget(key)
            any_published = True
            self.stdout.write(f"{'restored' if key in restore else 'published'}: {key}")
        self._record(
            client,
            templates,
            floors,
            history,
            remote_rows=None if any_published else list(remote.values()),
        )

    def _record(self, client, templates, floors, history, *, remote_rows=None) -> None:
        """Record per purpose the source version and the version new sends pin.

        Relay assigns the numbers at publish time and a durable delivery pins
        one of them (``MAIL_TEMPLATE_VERSION_RESOLVER``). A shipped purpose
        with no published version has no contract to pin, so the import fails
        instead of leaving sends on the package's unresolved default 1.
        """

        rows = client.templates() if remote_rows is None else remote_rows
        published = {row["key"]: row.get("latest_version") for row in rows}
        missing = sorted(
            template.key for template in templates if published.get(template.key) is None
        )
        if missing:
            raise CommandError(
                "Relay published no transactional template version for: " + ", ".join(missing)
            )
        existing = {
            row.key: row
            for row in MailTemplatePublication.objects.filter(
                key__in=[template.key for template in templates]
            )
        }
        for template in templates:
            floor = floors[template.key]
            pin = floor
            if published[template.key] > floor:
                pin = newest_compatible(history.get(template.key), template, floor)
            values = {
                "version": pin,
                "source_digest": template.source_digest(),
                "source_version": floor,
            }
            row = existing.get(template.key)
            if row is None or any(getattr(row, field) != value for field, value in values.items()):
                MailTemplatePublication.objects.update_or_create(key=template.key, defaults=values)
            if pin != floor:
                self.stdout.write(
                    f"pinned: {template.key} v{pin} (published over repository v{floor})"
                )


class _VersionHistory:
    """Relay version histories, fetched at most once per purpose per run."""

    def __init__(self, client):
        self._client = client
        self._versions: dict[str, tuple[dict, ...]] = {}

    def prefetch(self, keys) -> None:
        keys = [key for key in keys if key not in self._versions]
        if len(keys) < 2:
            return
        with ThreadPoolExecutor(max_workers=min(16, len(keys))) as pool:
            futures = {key: pool.submit(self._client.template_versions, key) for key in keys}
            for key, future in futures.items():
                self._versions[key] = future.result()

    def get(self, key) -> tuple[dict, ...]:
        if key not in self._versions:
            self._versions[key] = self._client.template_versions(key)
        return self._versions[key]

    def forget(self, key) -> None:
        self._versions.pop(key, None)


def _recorded_source(row, stored, template) -> int | None:
    """The recorded source version, when the shipped file is the one last mirrored."""

    if row is None or row.source_version is None or stored is None:
        return None
    latest = stored.get("latest_version")
    if row.source_digest != template.source_digest() or not isinstance(latest, int):
        return None
    # A Relay catalog older than the record (restored database) cannot hold
    # the recorded version; mirror again instead of pinning a missing one.
    return row.source_version if latest >= row.source_version else None


def _needs_history(row, stored, template) -> bool:
    if stored is None:
        return False
    source = _recorded_source(row, stored, template)
    if source is not None:
        return stored.get("latest_version") != row.version
    if row is None or not row.source_digest:
        return True
    return not _draft_differs(stored, template.draft())


def _unchanged_source(row, stored, template, versions) -> int | None:
    """The Relay version carrying the shipped file, or ``None`` to publish it.

    - The file is the one last mirrored: its recorded version, whatever the
      Relay draft and later versions now hold (a CLI edit stays).
    - No record yet (the first run of this logic, or a new purpose): the
      newest published version whose content is exactly the file's and that
      is not older than the previously recorded pin, so an edit published
      with the CLI before this record existed stays too.
    - The file changed: unchanged only if Relay's draft and *latest*
      published version already carry it, which is the run that died after
      publishing; a run that died between PUT and publish leaves a matching
      draft over a stale published version and is published again.
    """

    if stored is None:
        return None
    source = _recorded_source(row, stored, template)
    if source is not None:
        return source
    draft = template.draft()
    if row is None or not row.source_digest:
        # The previous import recorded the version it published or found for
        # the file it shipped; a match older than that is a file reverted to
        # an earlier text in this same release, which must be published anew.
        oldest = 1 if row is None else row.version
        matching = [
            version["version"]
            for version in versions(template.key)
            if version["version"] >= oldest and _version_carries(version, draft)
        ]
        return max(matching, default=None)
    if _draft_differs(stored, draft):
        return None
    published = versions(template.key)
    if not published:
        return None
    latest = max(published, key=lambda version: version["version"])
    return latest["version"] if _version_carries(latest, draft) else None


def _version_carries(version, draft) -> bool:
    return (
        version.get("subject") == draft["subject"]
        and version.get("markdown_body") == draft["markdown_body"]
        and version.get("required_context") == draft["required_context"]
    )


def _draft_differs(stored: dict, draft: dict) -> bool:
    return any(stored.get(field) != value for field, value in draft.items())
