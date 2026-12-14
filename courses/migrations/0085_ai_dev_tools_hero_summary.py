"""Seed the AI Dev Tools Zoomcamp answer-first summary under its hero lede.

Marketer loser audit 2026-12-14, section 3 (prompt D24), owner-approved.
Facts checked against the live course page and the course repository on
2026-12-14: free, 9 weeks, Alexey Grigorev instructs, the modules name
Claude Code and Cursor, specs and coding agents, tests, containers and
CI/CD deployment, self-paced start, certificate only in a live cohort.
Only a family without a curated summary gets it.
"""

from django.db import migrations

AI_DEV_TOOLS_SUMMARY = (
    "AI Dev Tools Zoomcamp is a free 9-week course by Alexey Grigorev at DataTalks.Club "
    "where you learn to build software with AI coding agents such as Claude Code and "
    "Cursor. You write specs, let coding agents implement and check the code, then test, "
    "containerize and deploy a full-stack application with CI/CD. Start self-paced today, "
    "certificate in the live cohort."
)


def set_ai_dev_tools_summary(apps, schema_editor):
    Course = apps.get_model("courses", "Course")
    Course.objects.filter(slug="ai-dev-tools-zoomcamp", hero_summary="").update(
        hero_summary=AI_DEV_TOOLS_SUMMARY
    )


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0084_course_hero_summary"),
    ]

    operations = [
        migrations.RunPython(set_ai_dev_tools_summary, migrations.RunPython.noop),
    ]
