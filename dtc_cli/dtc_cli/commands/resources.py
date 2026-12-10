"""Manage public resource landing pages and their gated destinations."""

from __future__ import annotations

import json
from urllib.parse import quote

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

API = "/api/v1/admin/resources"


@click.group()
def resources() -> None:
    """List, inspect or update the website's resource pages."""


@resources.command("list")
def resources_list() -> None:
    """List published resource pages."""
    emit(get_client().get(API), "json")


@resources.command("show")
@click.argument("slug")
def resources_show(slug: str) -> None:
    """Show one resource's landing page fields and destination."""
    emit(get_client().get(f"{API}/{quote(slug, safe='')}"), "json")


@resources.command("update")
@click.argument("slug")
@click.option("--title", help="Title on the landing page.")
@click.option("--page-lead", "--description", help="Landing page description.")
@click.option("--inside", multiple=True, help="What's inside bullet. Repeat to replace the list.")
@click.option("--category", help="Category in the Resources catalogue.")
@click.option("--course-slug", help="Associated course. Pass an empty string for none.")
@click.option("--preview-image", help="Website path or URL of the preview image.")
@click.option("--preview-alt", help="Accessible description of the preview image.")
@click.option("--target-url", help="Destination after confirmation. Empty uses the generated PDF.")
@click.option(
    "--from-json",
    type=click.File("r", encoding="utf-8"),
    help="Read fields from a JSON file or stdin (-). Use null to restore a field's default.",
)
@click.option("--dry-run", is_flag=True, help="Validate and show the result without saving.")
def resources_update(slug: str, from_json, dry_run: bool, **fields: object) -> None:
    """Change website fields for one resource."""
    body = {}
    if from_json is not None:
        try:
            body = json.load(from_json)
        except (ValueError, UnicodeError) as exc:
            raise click.UsageError("--from-json must contain valid JSON.") from exc
        if not isinstance(body, dict):
            raise click.UsageError("--from-json must contain a JSON object.")
    for name, value in fields.items():
        if value is not None and value != ():
            body[name] = list(value) if isinstance(value, tuple) else value
    if not body:
        raise click.UsageError("Provide at least one field to update.")
    if dry_run:
        body["dry_run"] = True
    emit(get_client().patch(f"{API}/{quote(slug, safe='')}", json_body=body), "json")
