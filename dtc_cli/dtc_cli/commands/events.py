"""``dtc events`` -- event lifecycle, speakers, banners, registrants, reminders."""

from __future__ import annotations

import base64
import csv
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import click
import httpx

from dtc_cli.client import APIError, DtcClient, EdgeBlockedError, get_client
from dtc_cli.output import emit, format_csv
from dtc_cli.pictures import validated_png, write_new_file

API = "/api/v1/admin"
# Picture uploads go in as few requests as the edge allows (intake cc786590).
# The edge WAF (AWSManagedRulesCommonRuleSet SizeRestrictions_BODY) refuses a
# request body of 8,192 bytes or more (measured 2026-12-09: 8,191 bytes reach
# the site, 8,192 get a CloudFront 403).  The CLI first tries
# PICTURE_CHUNK_RAW_BYTES (an ~800 KB picture in 9 requests, once the edge lets
# picture uploads through) and, when the edge refuses that first chunk, sends
# the picture in BANNER_CHUNK_RAW_BYTES chunks: 5,700 raw bytes are 7,600
# base64 characters, which with the JSON envelope stay under 8,192 bytes.
PICTURE_CHUNK_RAW_BYTES = 96 * 1024
BANNER_CHUNK_RAW_BYTES = 5_700

BANNER_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
DOWNLOAD_FORMATS = {
    "meetup": ("card", (1000, 1000)),
    "youtube": ("poster", (1280, 720)),
}


def _split_csv(value: str | None) -> list[str] | None:
    if value is None:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _load_json_or_file(raw: str | None, *, label: str) -> Any:
    if raw is None:
        return None
    text = Path(raw[1:]).read_text(encoding="utf-8") if raw.startswith("@") else raw
    try:
        return json.loads(text)
    except ValueError as exc:
        raise click.UsageError(
            f"{label} must be valid JSON (or @path/to/file.json): {exc}"
        ) from exc


def _event_ref(event_ref: str) -> str:
    """The path segment naming an event: its UUID, numeric public_id or slug.

    Event detail accepts all three without a list call first.
    """
    ref = event_ref.strip()
    if not ref or "/" in ref:
        raise click.ClickException(f"Event '{event_ref}' not found.")
    return quote(ref, safe="")


@click.group()
def events() -> None:
    """Manage DataTalks.Club events."""


@events.command("list")
@click.option(
    "--status",
    type=click.Choice(["draft", "upcoming", "in_progress", "past", "cancelled", "archived"]),
    default=None,
    help="Draft, cancelled and archived are stored; upcoming, in_progress and past "
    "follow from the event's start and end time.",
)
@click.option("--upcoming", is_flag=True, help="Show only upcoming events.")
@click.option("--past", is_flag=True, help="Show only past events.")
@click.option(
    "--limit",
    type=click.IntRange(1, 200),
    default=None,
    help="Rows to return (server default 20, at most 200); newest first, "
    "soonest first with --upcoming.",
)
@click.option("--format", "fmt", type=click.Choice(["json", "table"]), default="json")
def events_list(
    status: str | None, upcoming: bool, past: bool, limit: int | None, fmt: str
) -> None:
    """List events."""
    params: dict[str, str] = {}
    if limit is not None:
        params["limit"] = str(limit)
    if status:
        params["status"] = status
    if upcoming:
        params["upcoming"] = "true"
    if past:
        params["past"] = "true"
    data = get_client().get(f"{API}/events", params=params or None)
    if fmt == "table":
        emit(
            data.get("items", []),
            "table",
            columns=[
                "public_id",
                "type",
                "status",
                "start_datetime",
                "title",
                "public_url",
                "qna_url",
            ],
        )
    else:
        emit(data, "json")


@events.command("get")
@click.argument("event")
def events_get(event: str) -> None:
    """Get a single event by public_id, slug, or UUID."""
    event_ref = _event_ref(event)
    emit(get_client().get(f"{API}/events/{event_ref}"))


@events.command("registrations-total")
@click.option(
    "--top",
    type=click.IntRange(min=1),
    default=None,
    help="Show only the top N events by site count (grand totals still cover all).",
)
@click.option(
    "--published-only",
    is_flag=True,
    help="Only published events.",
)
@click.option("--format", "fmt", type=click.Choice(["json", "table"]), default="json")
def events_registrations_total(top: int | None, published_only: bool, fmt: str) -> None:
    """Event registration totals (site counts plus raw per-status counts)."""
    params: dict[str, str] = {}
    if top is not None:
        params["top"] = str(top)
    if published_only:
        params["published_only"] = "true"
    data = get_client().get(f"{API}/events/registrations/totals", params=params or None)
    if fmt == "table":
        rows = [
            {
                "public_id": row.get("public_id") or "",
                "title": (row.get("title") or "")[:60],
                "status": row.get("status"),
                "published": row.get("is_published"),
                "site_count": row.get("site_count"),
                "no_dedup": row.get("no_dedup_count"),
                "all_status": row.get("all_status_count"),
                "provider_eligible": (row.get("provider") or {}).get("eligible"),
                "native_counted": (row.get("native") or {}).get("counted"),
                "starts_at": (row.get("start_datetime") or "")[:16].replace("T", " "),
            }
            for row in data.get("events", [])
        ]
        emit(
            rows,
            "table",
            columns=[
                "public_id",
                "title",
                "status",
                "published",
                "site_count",
                "no_dedup",
                "all_status",
                "provider_eligible",
                "native_counted",
                "starts_at",
            ],
        )
        totals = data.get("totals", {})
        click.echo(
            f"events={totals.get('events')} "
            f"site_total={totals.get('site_total')} "
            f"no_dedup_total={totals.get('no_dedup_total')} "
            f"all_status_total={totals.get('all_status_total')}"
        )
    else:
        emit(data, "json")


@events.group("pictures")
def events_pictures() -> None:
    """Download the site's artwork for a published event."""


def _validated_download(picture: Any, dimensions: tuple[int, int]) -> bytes:
    return validated_png(
        picture,
        dimensions,
        error="The event pictures API returned an invalid PNG, size, or SHA-256.",
    )


@events_pictures.command("download")
@click.argument("event")
@click.option(
    "--format",
    "platform",
    type=click.Choice(tuple(DOWNLOAD_FORMATS)),
    required=True,
    help="Meetup square PNG (1000 × 1000) or YouTube PNG (1280 × 720).",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="New file path. Defaults to event-<public_id>-<format>.png in this directory.",
)
def events_pictures_download(event: str, platform: str, output: Path | None) -> None:
    """Download by public ID, slug, or UUID without changing the event."""
    variant, dimensions = DOWNLOAD_FORMATS[platform]
    event_ref = _event_ref(event)
    # Allow for a cold renderer, which the server waits up to 90 seconds for.
    try:
        result = get_client(timeout=95.0).get(
            f"{API}/events/{event_ref}/pictures/download", params={"format": platform}
        )
    except APIError as exc:
        raise click.ClickException(str(exc)) from exc
    pictures = result.get("pictures")
    public_id = result.get("public_id")
    if (
        result.get("stored") != []
        or type(public_id) is not int
        or public_id < 1
        or not isinstance(pictures, dict)
    ):
        raise click.ClickException("The event pictures API returned an invalid download response.")
    image = _validated_download(pictures.get(variant), dimensions)
    target = output if output is not None else Path(f"event-{public_id}-{platform}.png")
    write_new_file(target, image)
    click.echo(f"Saved {target}")


def _apply_common_flags(func: Any) -> Any:
    options = [
        click.option("--title", default=None, help="Event title (Title Case)."),
        click.option("--slug", default=None, help="URL slug (auto-derived from title if omitted)."),
        click.option("--description", default=None, help="Markdown description."),
        click.option(
            "--description-file",
            type=click.Path(exists=True, dir_okay=False, path_type=Path),
            default=None,
            help="Read Markdown description from UTF-8 file.",
        ),
        click.option(
            "--type",
            "event_type",
            default=None,
            help=(
                "DTC event type (podcast, webinar, workshop, conference, meetup, "
                "office-hours, project-of-the-week)."
            ),
        ),
        click.option(
            "--kind",
            type=click.Choice(["standard", "workshop", "meetup", "q_and_a"]),
            default=None,
        ),
        click.option(
            "--platform",
            type=click.Choice(["zoom", "custom", "in_person"]),
            default=None,
            help="Where it runs (create default: custom).",
        ),
        click.option("--start-datetime", default=None, help="ISO 8601 datetime."),
        click.option("--end-datetime", default=None, help="ISO 8601 datetime."),
        click.option("--timezone", default=None, help="IANA timezone (default Europe/Berlin)."),
        click.option(
            "--location",
            default=None,
            help=(
                "Public stream URL or venue (create default: the site's default stream URL, "
                "https://www.youtube.com/@DataTalksClub/)."
            ),
        ),
        click.option("--join-url", default=None, help="Protected join URL (sent to registrants)."),
        click.option("--recording-url", default=None, help="YouTube/recording URL."),
        click.option("--speakers", default=None, help="Comma-separated speaker short keys."),
        click.option("--tags", default=None, help="Comma-separated display tags."),
        click.option("--season", type=int, default=None, help="Podcast season number."),
        click.option("--episode", type=int, default=None, help="Podcast episode number."),
        click.option(
            "--materials",
            default=None,
            help="JSON array of {label, url} objects (or @file.json).",
        ),
        click.option(
            "--reminder-intervals",
            default=None,
            help="Comma-separated intervals (e.g. 24h,20m or 24h or none).",
        ),
        click.option(
            "--sponsor-sharing/--no-sponsor-sharing",
            "sponsor_sharing_enabled",
            default=None,
            help="Show sponsor email-sharing consent checkbox on registration.",
        ),
        click.option(
            "--collect-company/--no-collect-company",
            default=None,
            help="Collect company name on registration.",
        ),
        click.option(
            "--sponsor-name",
            default=None,
            help="Who registrants consent to share their email with (see --sponsor-sharing).",
        ),
        click.option(
            "--sponsor",
            "sponsors",
            default=None,
            help=(
                "Sponsored event: comma-separated sponsor directory keys (e.g. dlthub), "
                "shown with their logos on the event page; '' clears."
            ),
        ),
        click.option(
            "--cohort",
            default=None,
            help=(
                "Course cohort the event is part of, as <course-slug>/<cohort-identifier> "
                "(e.g. de-zoomcamp/2027): a chip on the event links the cohort page, and the "
                "event's Q&A link opens the cohort's shared room when it has one; '' unlinks."
            ),
        ),
        click.option(
            "--cohort-qna-host/--no-cohort-qna-host",
            "cohort_qna_host",
            default=None,
            help=(
                "Make this event's website Q&A the room every event of its cohort shares "
                "(one host per cohort; the previous host stops being one)."
            ),
        ),
        click.option(
            "--registration-rule",
            type=click.Choice(["open", "course_referrals"]),
            default=None,
            help=(
                "Who may register: open (anyone), or course_referrals (a signed-in member "
                "once --referral-threshold people they invited confirm a registration on "
                "--referral-campaign)."
            ),
        ),
        click.option(
            "--referral-campaign",
            default=None,
            help="Registration campaign slug whose confirmed invites count (course_referrals).",
        ),
        click.option(
            "--referral-cohort",
            default=None,
            help=(
                "Cohort slug whose registrations count (course_referrals; default: the "
                "edition the campaign promotes when the rule is set)."
            ),
        ),
        click.option(
            "--referral-threshold",
            type=click.IntRange(min=1),
            default=None,
            help="Confirmed invites a member needs to register (course_referrals).",
        ),
        click.option(
            "--publish/--no-publish",
            default=None,
            help=(
                "Publish immediately (create default: true). On update, --no-publish "
                "archives a published event (no emails)."
            ),
        ),
    ]
    for opt in reversed(options):
        func = opt(func)
    return func


def _build_event_payload(kwargs: dict[str, Any], *, is_create: bool) -> dict[str, Any]:
    body: dict[str, Any] = {}
    desc_file = kwargs.pop("description_file", None)
    if desc_file is not None:
        if kwargs.get("description") is not None:
            raise click.UsageError("Use either --description or --description-file, not both.")
        body["description"] = desc_file.read_text(encoding="utf-8")

    mapping = {
        "title": "title",
        "slug": "slug",
        "description": "description",
        "event_type": "type",
        "kind": "kind",
        "platform": "platform",
        "start_datetime": "start_datetime",
        "end_datetime": "end_datetime",
        "timezone": "timezone",
        "location": "location",
        "join_url": "zoom_join_url",
        "recording_url": "recording_url",
        "season": "season",
        "episode": "episode",
        "reminder_intervals": "reminder_intervals",
        "sponsor_sharing_enabled": "sponsor_sharing_enabled",
        "collect_company": "collect_company",
        "sponsor_name": "sponsor_name",
        "cohort": "cohort",
        "cohort_qna_host": "cohort_qna_host",
        "registration_rule": "registration_rule",
        "referral_campaign": "referral_campaign",
        "referral_cohort": "referral_cohort",
        "referral_threshold": "referral_threshold",
        "publish": "publish",
    }
    for cli_key, api_key in mapping.items():
        val = kwargs.get(cli_key)
        if val is not None:
            body[api_key] = val

    if kwargs.get("speakers") is not None:
        body["speakers"] = _split_csv(kwargs["speakers"])
    if kwargs.get("tags") is not None:
        body["tags"] = _split_csv(kwargs["tags"])
    if kwargs.get("sponsors") is not None:
        body["sponsors"] = _split_csv(kwargs["sponsors"])
    if kwargs.get("materials") is not None:
        body["materials"] = _load_json_or_file(kwargs["materials"], label="--materials")
    if is_create:
        body.setdefault("publish", True)
        body.setdefault("timezone", "Europe/Berlin")
    return body


DEFAULT_BANNER_GENERATOR_DIR = Path.home() / "git" / "banner-generator"
# A stuck headless render must not hang ``dtc events create`` with no output.
BANNER_RENDER_TIMEOUT_SECONDS = 180
BANNER_TEMPLATE = "dtc-event-speaker"


def _sniff_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _picture_labels(start_raw: str, tz_name: str) -> tuple[str, str]:
    """``("Tue 13 Dec 2022", "17:00 CET")`` in the event's own timezone."""
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise click.UsageError(f"Unknown --timezone {tz_name!r}.") from exc
    try:
        start = datetime.fromisoformat(start_raw)
    except ValueError as exc:
        raise click.UsageError("--start-datetime must be ISO 8601.") from exc
    local = start.replace(tzinfo=zone) if start.tzinfo is None else start.astimezone(zone)
    return (
        f"{local:%a} {local.day} {local:%b %Y}",
        f"{local:%H:%M} {local.tzname() or tz_name}",
    )


def _speaker_entries(client: Any, shorts: list[str], workdir: Path) -> list[dict[str, Any]]:
    """Name and local portrait for each speaker short key.

    The name comes from the speakers API (the short key when the speaker is new);
    the portrait is the site's ``/images/authors/<short>.jpg``, left out (the
    template then draws initials) when the site has none.
    """
    entries: list[dict[str, Any]] = []
    base_url = str(getattr(client, "base_url", "") or "").rstrip("/")
    for short in shorts:
        name = short
        try:
            found = client.get(f"{API}/events/speakers", params={"search": short})
            for item in found.get("items") or []:
                if str(item.get("short")) == short:
                    name = str(item.get("name") or short)
                    break
        except Exception:  # noqa: BLE001 - a missing name falls back to the short key
            pass
        entry: dict[str, Any] = {"name": name}
        if base_url:
            try:
                response = httpx.get(
                    f"{base_url}/images/authors/{short}.jpg", timeout=20.0, follow_redirects=True
                )
                if response.status_code == 200 and _sniff_mime(response.content):
                    portrait = workdir / f"{short}.jpg"
                    portrait.write_bytes(response.content)
                    entry["image_url"] = portrait.resolve().as_uri()
            except httpx.HTTPError:
                pass
        entries.append(entry)
    return entries


def _sponsor_entry(client: Any, key: str, workdir: Path) -> dict[str, Any] | None:
    """Name and local logo of a sponsor directory entry, for the picture's sponsor row."""
    try:
        found = client.get(f"{API}/sponsors", params={"key": key})
    except Exception:  # noqa: BLE001 - the picture is still useful without the sponsor
        return None
    items = [item for item in found.get("items") or [] if str(item.get("key")) == key]
    if not items:
        return None
    entry: dict[str, Any] = {"name": str(items[0].get("name") or key)}
    logo = str(items[0].get("logo_url") or "")
    base_url = str(getattr(client, "base_url", "") or "").rstrip("/")
    if logo:
        try:
            response = httpx.get(
                logo if logo.startswith("http") else f"{base_url}{logo}",
                timeout=20.0,
                follow_redirects=True,
            )
            mime = _sniff_mime(response.content) if response.status_code == 200 else None
            if mime:
                path = workdir / f"sponsor-{key}.{mime.split('/')[1]}"
                path.write_bytes(response.content)
                entry["logo_url"] = path.resolve().as_uri()
        except httpx.HTTPError:
            pass
    return entry


def render_standard_picture(
    body: dict[str, Any],
    *,
    client: Any,
    generator_dir: Path,
    output: Path,
) -> Path:
    """Render the standard event picture with banner-generator (``dtc-event-speaker``).

    Runs ``uv run banner-generator render`` in the local banner-generator
    checkout; see its README, "DataTalks.Club event pictures".
    """
    missing = [
        flag
        for flag, key in (
            ("--title", "title"),
            ("--type", "type"),
            ("--start-datetime", "start_datetime"),
            ("--speakers", "speakers"),
        )
        if not body.get(key)
    ]
    if missing:
        raise click.UsageError(
            f"Rendering the standard picture needs {', '.join(missing)} (or pass --banner)."
        )
    if not (generator_dir / "pyproject.toml").is_file():
        raise click.UsageError(
            f"banner-generator not found at {generator_dir}. Pass --banner FILE, or point "
            "--banner-generator-dir / DTC_BANNER_GENERATOR_DIR at a checkout."
        )
    uv = shutil.which("uv")
    if uv is None:
        raise click.UsageError("Rendering the standard picture needs `uv` on PATH.")
    date_label, time_label = _picture_labels(
        str(body["start_datetime"]), str(body.get("timezone") or "Europe/Berlin")
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dtc-event-picture-") as tmp:
        workdir = Path(tmp)
        spec = {
            "template": BANNER_TEMPLATE,
            "format": "png",
            "size": "luma",
            "output": str(output.resolve()),
            "kind": str(body["type"]),
            "title": str(body["title"]),
            "date_label": date_label,
            "time_label": time_label,
            "speakers": _speaker_entries(client, list(body["speakers"]), workdir),
        }
        # A sponsored event shows its (first) sponsor's logo on the picture.
        sponsor = (
            _sponsor_entry(client, str(body["sponsors"][0]), workdir)
            if body.get("sponsors")
            else None
        )
        if sponsor is not None:
            spec["sponsor"] = sponsor
        spec_path = workdir / "event-picture.json"
        spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        click.echo(
            f"Rendering the standard picture with banner-generator "
            f"(up to {BANNER_RENDER_TIMEOUT_SECONDS}s; pass --banner FILE to skip)...",
            err=True,
        )
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, local trusted tool
                [
                    uv,
                    "run",
                    "--project",
                    str(generator_dir),
                    "banner-generator",
                    "render",
                    str(spec_path),
                ],
                cwd=str(generator_dir),
                capture_output=True,
                text=True,
                check=False,
                timeout=BANNER_RENDER_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise click.ClickException(
                f"banner-generator did not finish rendering the standard picture within "
                f"{BANNER_RENDER_TIMEOUT_SECONDS}s; no event was created. Check the "
                f"banner-generator checkout at {generator_dir} (e.g. its browser install), "
                "or pass --banner FILE with a 1000x1000 picture."
            ) from exc
        if completed.returncode != 0 or not output.is_file():
            detail = (completed.stderr or completed.stdout).strip().splitlines()[-5:]
            raise click.ClickException(
                "banner-generator failed to render the standard picture:\n" + "\n".join(detail)
            )
    return output


def _send_in_chunks(
    raw_bytes: bytes,
    send: Callable[[dict[str, Any], dict[str, str] | None], dict[str, Any]],
    mime: str,
) -> tuple[str, dict[str, Any]]:
    """Send ``raw_bytes`` as one chunked upload; return its upload id and the last response.

    Large chunks first; if the edge refuses the first one, start again with a
    new upload id in chunks that fit under the edge's body limit.
    """
    for size in (PICTURE_CHUNK_RAW_BYTES, BANNER_CHUNK_RAW_BYTES):
        upload_id = str(uuid.uuid4())
        chunks = [raw_bytes[offset : offset + size] for offset in range(0, len(raw_bytes), size)]
        last: dict[str, Any] = {}
        for index, chunk in enumerate(chunks):
            body = {
                "upload_id": upload_id,
                "chunk_index": index,
                "chunk_count": len(chunks),
                "content_type": mime,
                "chunk_base64": base64.b64encode(chunk).decode("ascii"),
            }
            headers = {"X-Banner-Upload-Chunk": "1"} if index > 0 else None
            try:
                last = send(body, headers)
            except EdgeBlockedError:
                # Only a refused first large chunk means "too big for the edge".
                if index > 0 or size == BANNER_CHUNK_RAW_BYTES:
                    raise
                break
        else:
            return upload_id, last
    raise AssertionError("unreachable: the small chunk size either returns or raises")


def _stage_picture(client: Any, raw_bytes: bytes, mime: str) -> str:
    """Send the picture in chunks before the create call; return its upload id."""

    def send(body: dict[str, Any], headers: dict[str, str] | None) -> dict[str, Any]:
        result: dict[str, Any] = client.post(
            f"{API}/events", json_body={"picture_chunk": body}, extra_headers=headers
        )
        return result

    upload_id, _ = _send_in_chunks(raw_bytes, send, mime)
    return upload_id


@events.command("create")
@_apply_common_flags
@click.option(
    "--banner",
    "banner_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="The event picture: a 1000x1000 PNG, JPEG or WebP. Without it the standard "
    "picture is rendered with banner-generator from the title, type, speakers and date.",
)
@click.option(
    "--banner-generator-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="banner-generator checkout used to render the standard picture "
    "(default: $DTC_BANNER_GENERATOR_DIR or ~/git/banner-generator).",
)
@click.option(
    "--banner-output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Keep the rendered standard picture at this path (default: a temporary file).",
)
def events_create(
    banner_file: Path | None,
    banner_generator_dir: Path | None,
    banner_output: Path | None,
    **kwargs: Any,
) -> None:
    """Create an event with its picture (published by default; --no-publish for draft).

    Every event has a picture from the moment it exists, so the picture is sent
    with the create call: --banner FILE, or else the standard picture rendered
    locally with banner-generator.
    """
    body = _build_event_payload(kwargs, is_create=True)
    if not str(body.get("description") or "").strip():
        raise click.UsageError(
            "Every event needs a description: pass --description or --description-file."
        )
    client = get_client()
    if banner_file is not None:
        raw_bytes = banner_file.read_bytes()
    else:
        generator_dir = banner_generator_dir or Path(
            os.environ.get("DTC_BANNER_GENERATOR_DIR") or DEFAULT_BANNER_GENERATOR_DIR
        )
        with tempfile.TemporaryDirectory(prefix="dtc-event-picture-out-") as out_tmp:
            output = banner_output or Path(out_tmp) / "event-picture.png"
            render_standard_picture(body, client=client, generator_dir=generator_dir, output=output)
            raw_bytes = output.read_bytes()
        click.echo(
            f"Rendered the standard picture ({len(raw_bytes)} bytes)"
            + (f": {banner_output}" if banner_output else "."),
            err=True,
        )
    mime = _sniff_mime(raw_bytes)
    if mime is None:
        raise click.UsageError("The picture must be a PNG, JPEG or WebP image.")
    body["picture"] = {"upload_id": _stage_picture(client, raw_bytes, mime)}
    emit(client.post(f"{API}/events", json_body=body))


@events.command("update")
@click.argument("event")
@_apply_common_flags
@click.option(
    "--picture",
    "picture_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Replace the picture (1000x1000 PNG, JPEG or WebP) in the same save as the other "
    "flags; an event missing both its description and picture needs both in one update.",
)
def events_update(event: str, picture_file: Path | None, **kwargs: Any) -> None:
    """Update an event. Only passed flags are sent."""
    event_ref = _event_ref(event)
    body = _build_event_payload(kwargs, is_create=False)
    client = get_client()
    if picture_file is not None:
        raw_bytes = picture_file.read_bytes()
        mime = _sniff_mime(raw_bytes)
        if mime is None:
            raise click.UsageError("The picture must be a PNG, JPEG or WebP image.")
        body["picture"] = {"upload_id": _stage_picture(client, raw_bytes, mime)}
    emit(client.patch(f"{API}/events/{event_ref}", json_body=body))


@events.command("publish")
@click.argument("event")
def events_publish(event: str) -> None:
    """Publish a draft event."""
    event_ref = _event_ref(event)
    emit(get_client().post(f"{API}/events/{event_ref}/publish"))


@events.command("cancel")
@click.argument("event")
@click.option("--reason", default="", help="Optional cancellation reason.")
def events_cancel(event: str, reason: str) -> None:
    """Cancel an event and notify active registrants."""
    event_ref = _event_ref(event)
    emit(get_client().post(f"{API}/events/{event_ref}/cancel", json_body={"reason": reason}))


@events.command("complete")
@click.argument("event")
@click.option("--recording-url", default="", help="Optional recording URL.")
def events_complete(event: str, recording_url: str) -> None:
    """Confirm an ended event and attach its recording.

    Whether an event is past follows from its end time; this refuses an event
    that has not ended yet.
    """
    event_ref = _event_ref(event)
    body = {"recording_url": recording_url} if recording_url else {}
    emit(get_client().post(f"{API}/events/{event_ref}/complete", json_body=body))


@events.command("upload-banner")
@click.argument("event")
@click.option(
    "--file",
    "banner_file",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to 1000x1000 PNG, JPEG, or WebP banner image.",
)
def events_upload_banner(event: str, banner_file: Path) -> None:
    """Upload a 1000x1000 event banner image."""
    mime = BANNER_MIME.get(banner_file.suffix.lower())
    if mime is None:
        raise click.UsageError("Banner file must be .png, .jpg, .jpeg, or .webp.")
    raw_bytes = banner_file.read_bytes()
    if not raw_bytes:
        raise click.UsageError("Banner file is empty.")
    event_ref = _event_ref(event)
    client = get_client()
    path = f"{API}/events/{event_ref}/banner"
    if len(raw_bytes) <= BANNER_CHUNK_RAW_BYTES:
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        emit(
            client.post(
                path,
                json_body={"content_type": mime, "image_base64": encoded},
            )
        )
        return

    def send(body: dict[str, Any], headers: dict[str, str] | None) -> dict[str, Any]:
        result: dict[str, Any] = client.post(path, json_body=body, extra_headers=headers)
        return result

    _, last_response = _send_in_chunks(raw_bytes, send, mime)
    emit(last_response)


@events.command("export-registrants")
@click.argument("event")
@click.option("--output", "-o", type=click.Path(dir_okay=False, path_type=Path), default=None)
@click.option("--format", "fmt", type=click.Choice(["csv", "json"]), default="csv")
@click.option(
    "--newsletter-only",
    is_flag=True,
    help="Only registrants with newsletter_consent=true.",
)
@click.option(
    "--sponsor-consented-only",
    is_flag=True,
    help="Only registrants who consented to sponsor sharing.",
)
def events_export_registrants(
    event: str,
    output: Path | None,
    fmt: str,
    newsletter_only: bool,
    sponsor_consented_only: bool,
) -> None:
    """Export event registrants to CSV or JSON."""
    event_ref = _event_ref(event)
    params: dict[str, str] = {}
    if newsletter_only:
        params["newsletter_only"] = "true"
    if sponsor_consented_only:
        params["sponsor_consented_only"] = "true"
    data = get_client().get(f"{API}/events/{event_ref}/registrants", params=params or None)
    rows = data.get("items", [])
    if fmt == "csv":
        fieldnames = [
            "email",
            "display_name",
            "status",
            "company",
            "newsletter_consent",
            "sponsor_sharing_consent",
            "created_at",
            "verified_at",
            "attended_at",
        ]
        rendered = format_csv(rows, fieldnames)
    else:
        rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        emit(
            {
                "event_id": data.get("event_id") or event,
                "exported": len(rows),
                "output": str(output),
            }
        )
    else:
        click.echo(rendered, nl=False)


@events.command("import-attendance")
@click.argument("event")
@click.option(
    "--file",
    "attendance_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="CSV (with 'email' column) or JSON array/object of emails.",
)
@click.option("--emails", default=None, help="Comma-separated email addresses.")
@click.option("--status", type=click.Choice(["attended", "no_show"]), default="attended")
def events_import_attendance(
    event: str, attendance_file: Path | None, emails: str | None, status: str
) -> None:
    """Mark registrants as attended or no_show."""
    email_list: list[str] = []
    if attendance_file is not None:
        raw = attendance_file.read_text(encoding="utf-8")
        if attendance_file.suffix.lower() == ".json":
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                email_list.extend(str(item) for item in parsed)
            elif isinstance(parsed, dict) and isinstance(parsed.get("emails"), list):
                email_list.extend(str(item) for item in parsed["emails"])
        else:
            reader = csv.DictReader(raw.splitlines())
            for row in reader:
                if row.get("email"):
                    email_list.append(row["email"].strip())
    if emails:
        email_list.extend(_split_csv(emails) or [])
    if not email_list:
        raise click.UsageError("Provide --file or --emails.")
    event_ref = _event_ref(event)
    emit(
        get_client().post(
            f"{API}/events/{event_ref}/attendance",
            json_body={"emails": email_list, "status": status},
        )
    )


def _scoped_message_result(
    result: dict[str, Any], registered_before: str, *, sending: bool
) -> None:
    """Check that the server applied ``registered_before`` to this message.

    A server that predates the cutoff ignores the field and messages the whole
    audience, so a reply that does not echo the cutoff, or echoes another
    instant, is an error rather than a preview or a receipt to trust.
    """
    echoed = result.get("registered_before")
    try:
        same_instant = isinstance(echoed, str) and datetime.fromisoformat(
            echoed
        ) == datetime.fromisoformat(registered_before)
    except ValueError:
        same_instant = False
    if same_instant:
        return
    state = "Nothing was sent." if not sending else "Check the server before retrying."
    raise click.ClickException(
        "The server did not confirm --registered-before "
        f"{registered_before!r} (it replied {echoed!r}): it may predate the option and "
        f"message the whole audience. {state} Update the site, or drop the flag to "
        "message everyone deliberately."
    )


@events.command("message")
@click.argument("event")
@click.option("--subject", required=True)
@click.option("--body", default=None)
@click.option(
    "--body-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--audience",
    type=click.Choice(["confirmed", "attended", "all_active"]),
    default="confirmed",
)
@click.option(
    "--registered-before",
    metavar="DATETIME",
    default=None,
    help=(
        "Only registrants whose registration was created before this instant "
        "(exclusive), such as everyone already registered when the event was "
        "rescheduled. An ISO 8601 datetime with an explicit UTC offset, e.g. "
        "2026-12-10T14:32:05Z or 2026-12-10T15:32:05+01:00; a time without an "
        "offset is refused. Omit it to message the whole audience."
    ),
)
@click.option("--dry-run", is_flag=True, help="Preview recipient count without sending.")
def events_message(
    event: str,
    subject: str,
    body: str | None,
    body_file: Path | None,
    audience: str,
    registered_before: str | None,
    dry_run: bool,
) -> None:
    """Email event registrants: queue one service announcement for the audience.

    The receipt's ``queued`` is the number of addresses handed to the mail
    queue and ``announcement_id`` names the announcement; Studio's
    announcement list shows what Relay did with each address.
    """
    if body_file is not None:
        if body is not None:
            raise click.UsageError("Use either --body or --body-file, not both.")
        body_text = body_file.read_text(encoding="utf-8")
    elif body is not None:
        body_text = body
    else:
        raise click.UsageError("Provide --body or --body-file.")
    event_ref = _event_ref(event)
    request: dict[str, Any] = {
        "subject": subject,
        "body": body_text,
        "audience": audience,
    }
    if registered_before is not None:
        request["registered_before"] = registered_before
    client = get_client()
    path = f"{API}/events/{event_ref}/message"
    if registered_before is not None and not dry_run:
        # The same selection as the preview, read once before the send, so a
        # server that would ignore the cutoff is caught by a request that
        # cannot send anything.
        preview = client.post(path, json_body={**request, "dry_run": True})
        _scoped_message_result(preview, registered_before, sending=False)
        click.echo(
            f"Scoped preview: {preview.get('recipient_count')} recipient(s) registered "
            f"before {preview['registered_before']}. Sending.",
            err=True,
        )
    result = client.post(path, json_body={**request, "dry_run": dry_run})
    if registered_before is not None:
        _scoped_message_result(result, registered_before, sending=not dry_run)
    emit(result)


@events.command("reminders")
@click.argument("event")
@click.option(
    "--intervals",
    default=None,
    help="Set reminder intervals (e.g. 24h,20m or 24h or none).",
)
def events_reminders(event: str, intervals: str | None) -> None:
    """Inspect or update per-event reminder intervals."""
    event_ref = _event_ref(event)
    body = {"reminder_intervals": intervals} if intervals is not None else {}
    emit(get_client().post(f"{API}/events/{event_ref}/reminders", json_body=body))


@events.group("speakers")
def speakers() -> None:
    """List or create event speakers."""


@speakers.command("list")
@click.option("--search", default=None)
def speakers_list(search: str | None) -> None:
    """List active speakers."""
    params = {"search": search} if search else None
    emit(get_client().get(f"{API}/events/speakers", params=params))


@speakers.command("create")
@click.option("--short", required=True, help="Person short key (matches _people/<short>.md).")
@click.option("--name", required=True, help="Display name.")
@click.option("--title", default="", help="Role or job title.")
@click.option("--bio", default="", help="Short biography.")
@click.option("--photo-url", default="", help="Optional photo URL.")
def speakers_create(short: str, name: str, title: str, bio: str, photo_url: str) -> None:
    """Create or update an event speaker profile."""
    emit(
        get_client().post(
            f"{API}/events/speakers",
            json_body={
                "short": short,
                "name": name,
                "title": title,
                "bio": bio,
                "photo_url": photo_url,
            },
        )
    )


@events.group("series")
def series() -> None:
    """Manage event series and attach/detach events."""


@series.command("list")
@click.option("--visibility", type=click.Choice(["public", "hidden"]), default=None)
def series_list(visibility: str | None) -> None:
    """List event series."""
    params = {"visibility": visibility} if visibility else None
    emit(get_client().get(f"{API}/event-series", params=params))


@series.command("get")
@click.argument("series_ref")
def series_get(series_ref: str) -> None:
    """Inspect one event series by id or slug."""
    emit(get_client().get(f"{API}/event-series/{series_ref}"))


@series.command("create")
@click.option("--name", required=True, help="Series display name.")
@click.option("--slug", default="", help="Optional URL slug (derived from name if omitted).")
@click.option("--description", default="", help="Markdown description.")
@click.option(
    "--visibility",
    type=click.Choice(["public", "hidden"]),
    default="public",
    show_default=True,
)
@click.option(
    "--cadence",
    type=click.Choice(["none", "weekly"]),
    default="none",
    show_default=True,
)
@click.option("--active/--inactive", "is_active", default=True, show_default=True)
def series_create(
    name: str,
    slug: str,
    description: str,
    visibility: str,
    cadence: str,
    is_active: bool,
) -> None:
    """Create an event series."""
    payload: dict[str, Any] = {
        "name": name,
        "description": description,
        "visibility": visibility,
        "cadence": cadence,
        "is_active": is_active,
    }
    if slug:
        payload["slug"] = slug
    emit(get_client().post(f"{API}/event-series", json_body=payload))


@series.command("update")
@click.argument("series_ref")
@click.option("--name", default=None, help="Updated display name.")
@click.option("--slug", default=None, help="Updated URL slug.")
@click.option("--description", default=None, help="Updated markdown description.")
@click.option("--visibility", type=click.Choice(["public", "hidden"]), default=None)
@click.option("--active/--inactive", "is_active", default=None)
def series_update(
    series_ref: str,
    name: str | None,
    slug: str | None,
    description: str | None,
    visibility: str | None,
    is_active: bool | None,
) -> None:
    """Update an event series."""
    payload: dict[str, Any] = {}
    if name is not None:
        payload["name"] = name
    if slug is not None:
        payload["slug"] = slug
    if description is not None:
        payload["description"] = description
    if visibility is not None:
        payload["visibility"] = visibility
    if is_active is not None:
        payload["is_active"] = is_active
    emit(get_client().patch(f"{API}/event-series/{series_ref}", json_body=payload))


@series.command("attach")
@click.argument("series_ref")
@click.argument("event_ref")
@click.option("--position", type=int, default=None, help="Optional 1-based position in the series.")
def series_attach(series_ref: str, event_ref: str, position: int | None) -> None:
    """Attach an event (public id, UUID, or slug) to a series."""
    payload: dict[str, Any] = {"event_id": event_ref}
    if position is not None:
        payload["position"] = position
    emit(get_client().post(f"{API}/event-series/{series_ref}/events", json_body=payload))


@series.command("detach")
@click.argument("series_ref")
@click.argument("event_ref")
def series_detach(series_ref: str, event_ref: str) -> None:
    """Detach an event from a series."""
    emit(
        get_client().post(
            f"{API}/event-series/{series_ref}/events/detach",
            json_body={"event_id": event_ref},
        )
    )


@events.group("launch")
def launch() -> None:
    """Inspect or explicitly launch an event's YouTube announcement."""


def _read_launch(client: DtcClient, event: str) -> dict[str, Any]:
    result = client.get(f"{API}/events/{_event_ref(event)}", params={"view": "launch"})
    status = result.get("launch")
    if not isinstance(status, dict):
        raise click.ClickException("This server does not expose event launch status.")
    return status


@launch.command("status")
@click.argument("event")
def launch_status(event: str) -> None:
    """Read the launch job and delivery counts for a public ID, slug, or UUID."""
    emit({"launch": _read_launch(get_client(), event)})


@launch.command("now")
@click.argument("event")
@click.option("--yes", is_flag=True, help="Confirm sending the launch announcement to attendees.")
@click.option("--if-match", help="Use the revision from a previously reviewed launch status.")
@click.option(
    "--youtube-url", help="Use this HTTPS YouTube video URL instead of the prepared link."
)
def launch_now(event: str, yes: bool, if_match: str | None, youtube_url: str | None) -> None:
    """Update Join and queue the event's announcement with its native Q&A link."""
    if not yes:
        raise click.UsageError("Pass --yes to confirm the attendee announcement.")
    client = get_client()
    status = _read_launch(client, event)
    event_id = uuid.UUID(status["event"]["id"])
    payload: dict[str, Any] = {"confirmed": True}
    if youtube_url is not None:
        payload["youtube_url"] = youtube_url
    emit(
        client.post(
            f"{API}/events/{event_id}/launch",
            json_body=payload,
            extra_headers={"If-Match": status["if_match"] if if_match is None else if_match},
        )
    )


@events.group("livestream")
def livestream() -> None:
    """Read and configure an event's livestream automation.

    Read-only ``show`` (alias ``read``) uses the already-authorized
    ``events.livestream.read`` scope; ``configure`` and ``retry`` use the
    already-authorized ``events.livestream.write`` / ``retry`` scopes. The
    Studio event-identity panel stays the fallback for the same rows.
    """


@livestream.command("show")
@click.argument("event")
def livestream_show(event: str) -> None:
    """Read an event's livestream automation status by public_id, slug, or UUID."""
    event_ref = _event_ref(event)
    emit(get_client().get(f"{API}/events/{event_ref}/livestream"))


@livestream.command("configure")
@click.argument("event")
@click.option(
    "--mode",
    type=click.Choice(["off", "auto", "manual"]),
    default=None,
    help="Automation mode (off, auto, or manual).",
)
@click.option(
    "--zoom-meeting-id",
    "zoom_meeting_id",
    default=None,
    help="Explicit 9-12 digit Zoom meeting id (spaces/dashes accepted).",
)
@click.option(
    "--privacy",
    type=click.Choice(["public", "unlisted"]),
    default=None,
    help="YouTube broadcast privacy.",
)
@click.option(
    "--source-ref",
    "source_ref",
    default=None,
    help="DataOps Card reference (e.g. dataops:card:<id>); omit to keep.",
)
def livestream_configure(
    event: str,
    mode: str | None,
    zoom_meeting_id: str | None,
    privacy: str | None,
    source_ref: str | None,
) -> None:
    """Configure an event's livestream automation (only passed flags are sent)."""
    body: dict[str, Any] = {}
    if mode is not None:
        body["mode"] = mode
    if zoom_meeting_id is not None:
        body["zoom_meeting_id"] = zoom_meeting_id
    if privacy is not None:
        body["privacy"] = privacy
    if source_ref is not None:
        body["source_ref"] = source_ref
    if not body:
        raise click.UsageError(
            "Provide at least one of --mode, --zoom-meeting-id, --privacy, --source-ref."
        )
    event_ref = _event_ref(event)
    emit(get_client().put(f"{API}/events/{event_ref}/livestream", json_body=body))


@livestream.command("retry")
@click.argument("event")
def livestream_retry_cmd(event: str) -> None:
    """Retry a failed livestream automation from its stored ids."""
    event_ref = _event_ref(event)
    emit(get_client().post(f"{API}/events/{event_ref}/livestream/retry"))


# ``read`` is the acceptance-criteria verb for the read-only status call.
livestream.add_command(livestream_show, "read")
