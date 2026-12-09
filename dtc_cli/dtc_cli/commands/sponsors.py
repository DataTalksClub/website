"""``dtc sponsors`` -- the sponsor directory (site.sponsors.*)."""

from __future__ import annotations

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

API = "/api/v1/admin/sponsors"


@click.group()
def sponsors() -> None:
    """List and add organizations in the sponsor directory."""


@sponsors.command("list")
@click.option("--key", default="", help="Only the sponsor with this key.")
@click.option("--lifecycle", default="", help="draft, active or archived.")
def sponsors_list_cmd(key: str, lifecycle: str) -> None:
    """List directory sponsors (key, name, URL, lifecycle)."""
    params = {name: value for name, value in (("key", key), ("lifecycle", lifecycle)) if value}
    emit(get_client().get(API, params=params), "json")


@sponsors.command("create")
@click.argument("key")
@click.option("--name", required=True, help="Display name.")
@click.option("--url", "site_url", required=True, help="The sponsor's own site.")
@click.option(
    "--lifecycle",
    type=click.Choice(["draft", "active"]),
    default="active",
    show_default=True,
)
def sponsors_create_cmd(key: str, name: str, site_url: str, lifecycle: str) -> None:
    """Add an organization to the sponsor directory (not listed on /sponsors).

    The logo is set in Studio; without one, pages show the sponsor's name.
    """
    body = {
        "key": key,
        "name": name,
        "url": site_url,
        "lifecycle": lifecycle,
        "assignments": [],
    }
    emit(get_client().post(API, json_body=body), "json")
