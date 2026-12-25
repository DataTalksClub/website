"""``dtc certificates`` -- per-course certificate templates, previews and issuing.

The Studio "Certificates" page is the primary way to generate certificates; this is the secondary
path for staff.  ``preview`` publishes nothing.  ``issue`` only prints the plan unless ``--yes`` is
passed, which queues every graduate without a certificate: the worker renders, publishes, records
the URL and emails them.  ``list`` shows the queue.  ``signer`` sets a cohort's instructor.
"""

from __future__ import annotations

import base64
from pathlib import Path

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

API = "/api/v1/admin"
IN_REQUEST = 3


@click.group()
def certificates() -> None:
    """Generate and inspect course certificates."""


@certificates.command("list")
def list_cmd() -> None:
    """Cohorts with a certificate template: date, instructor, graduates and queue state."""
    emit(get_client().get(f"{API}/certificates"), "json")


@certificates.command("preview")
@click.argument("cohort_slug")
@click.option("--name", required=True, help="Name to print, e.g. 'Rick Astley'.")
@click.option("--format", "fmt", type=click.Choice(["pdf", "png"]), default="pdf")
@click.option("--out", type=click.Path(path_type=Path), default=None, help="Output file path.")
def preview_cmd(cohort_slug: str, name: str, fmt: str, out: Path | None) -> None:
    """Render one throwaway certificate; nothing is published or recorded."""
    data = get_client().post(
        f"{API}/cohorts/{cohort_slug}/certificates/preview",
        json_body={"name": name, "format": fmt},
    )
    target = out or Path(data["filename"])
    target.write_bytes(base64.b64decode(data["content_base64"]))
    click.echo(f"Wrote {target} (certificate date: {data['date']})")


@certificates.command("signer")
@click.argument("cohort_slug")
@click.option("--name", default=None, help="Instructor's name.")
@click.option("--title", default=None, help="Printed under the signature, e.g. 'Instructor'.")
@click.option(
    "--signature",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    default=None,
    help="Signature image, .png or .svg, at most 45 KB.",
)
def signer_cmd(
    cohort_slug: str, name: str | None, title: str | None, signature: Path | None
) -> None:
    """Show or set who signs a cohort's certificates; without a signer nothing is issued."""
    body = {"instructor_name": name, "instructor_title": title}
    if signature is not None:
        media = {".png": "image/png", ".svg": "image/svg+xml"}.get(signature.suffix.lower())
        if media is None:
            raise click.UsageError("--signature must be a .png or .svg file")
        encoded = base64.b64encode(signature.read_bytes()).decode("ascii")
        body["signature_image"] = f"data:{media};base64,{encoded}"
    body = {key: value for key, value in body.items() if value is not None}
    path = f"{API}/courses/{cohort_slug}/certificate-template"
    data = get_client().put(path, json_body=body) if body else get_client().get(path)
    emit(data, "json")


@certificates.command("issue")
@click.argument("cohort_slug")
@click.option("--yes", is_flag=True, help="Queue the missing certificates and email them.")
@click.option(
    "--enrollment-id",
    "enrollment_ids",
    type=int,
    multiple=True,
    help="Render only these now, replacing their files; sends no email.",
)
@click.option(
    "--reissue-date",
    help="Keep existing certificate URLs and print this original date (YYYY-MM-DD).",
)
def issue_cmd(
    cohort_slug: str, yes: bool, enrollment_ids: tuple[int, ...], reissue_date: str | None
) -> None:
    """Plan (default) or issue certificates for a cohort's graduates."""
    body: dict = {}
    if yes:
        body["confirm"] = cohort_slug
    if enrollment_ids:
        body["enrollment_ids"] = list(enrollment_ids)
    if reissue_date is not None:
        if not enrollment_ids:
            raise click.UsageError("--reissue-date requires at least one --enrollment-id")
        body["reissue_date"] = reissue_date
    path = f"{API}/cohorts/{cohort_slug}/certificates/issue"
    if not (yes and enrollment_ids):
        emit(get_client().post(path, json_body=body), "json")
        return
    # Rendered inside the request, so a few at a time (the server refuses more).
    for start in range(0, len(enrollment_ids), IN_REQUEST):
        chunk = {**body, "enrollment_ids": list(enrollment_ids[start : start + IN_REQUEST])}
        emit(get_client().post(path, json_body=chunk), "json")
