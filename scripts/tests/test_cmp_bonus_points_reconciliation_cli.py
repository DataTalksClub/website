from scripts.prod.import_cmp_enrollment_bonus_points import _parser


def test_bonus_points_reconciliation_is_dry_run_by_default() -> None:
    args = _parser().parse_args(
        [
            "--database",
            ".tmp/example.sqlite3",
            "--source",
            ".tmp/source.sqlite3",
        ]
    )

    assert args.apply is False
    assert args.source_course is None
    assert args.target_cohort is None


def test_bonus_points_reconciliation_requires_explicit_apply() -> None:
    args = _parser().parse_args(
        [
            "--database",
            ".tmp/example.sqlite3",
            "--source",
            ".tmp/source.sqlite3",
            "--source-course",
            "production-ai-agents-generative-media",
            "--target-cohort",
            "production-ai-agents-generative-media-2026",
            "--apply",
        ]
    )

    assert args.apply is True
    assert args.source_course == "production-ai-agents-generative-media"
    assert args.target_cohort == "production-ai-agents-generative-media-2026"
