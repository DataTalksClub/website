"""The bonus-points repair command: read-only by default and always cohort-scoped."""

from __future__ import annotations

import pytest

from scripts.prod.import_cmp_enrollment_bonus_points import _parser
from scripts.prod.target import REQUIRED_DEPLOYED_ENVIRONMENT, TargetRefused, resolve_target

SCOPE = [
    "--source",
    ".tmp/source.sqlite3",
    "--source-course",
    "production-ai-agents-generative-media",
    "--target-cohort",
    "production-ai-agents-generative-media-2026",
]
PRODUCTION = ["--deployment-target", "website-production"]
OPT_IN = ["--allow-production-write", "website-production"]
DEPLOYED_ENVIRONMENT = dict.fromkeys(REQUIRED_DEPLOYED_ENVIRONMENT, "set")


def test_documented_production_dry_run_resolves_and_does_not_apply() -> None:
    args = _parser().parse_args([*PRODUCTION, *OPT_IN, *SCOPE])

    target = resolve_target(args, environ=DEPLOYED_ENVIRONMENT)

    assert target.deployed is True
    assert args.apply is False


def test_production_dry_run_without_the_opt_in_is_refused() -> None:
    args = _parser().parse_args([*PRODUCTION, *SCOPE])

    with pytest.raises(TargetRefused, match="--allow-production-write website-production"):
        resolve_target(args, environ=DEPLOYED_ENVIRONMENT)


@pytest.mark.parametrize("flag", ["--source-course", "--target-cohort"])
def test_there_is_no_unscoped_all_cohorts_mode(flag: str) -> None:
    index = SCOPE.index(flag)
    unscoped = SCOPE[:index] + SCOPE[index + 2 :]

    with pytest.raises(SystemExit):
        _parser().parse_args(["--database", ".tmp/example.sqlite3", *unscoped])


def test_writing_requires_explicit_apply() -> None:
    args = _parser().parse_args(["--database", ".tmp/example.sqlite3", *SCOPE, "--apply"])

    assert args.apply is True
