"""``dtc accounts`` -- safe management helpers for allowlisted test accounts."""

from __future__ import annotations

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

RESET_TEST_USER_API = "/api/accounts/reset-test-user/"


@click.group()
def accounts() -> None:
    """Manage allowlisted test accounts."""


@accounts.command("reset-test-user")
@click.argument("email")
def reset_test_user_cmd(email: str) -> None:
    """Wipe an allowlisted test account (e.g. orin.vale.ops@gmail.com) for fresh login testing."""
    emit(get_client().post(RESET_TEST_USER_API, json_body={"email": email}), "json")
