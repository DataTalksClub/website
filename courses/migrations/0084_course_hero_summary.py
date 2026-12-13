"""Give a course family an answer-first summary under its hero lede.

``Course.hero_summary`` is curated in the database, never synced from the
course repository. LLM Zoomcamp gets its first one here (Marketer citability
test D19, owner-approved 2026-12-13); a family without one draws nothing.
"""

from django.db import migrations, models

LLM_ZOOMCAMP_SUMMARY = (
    "LLM Zoomcamp is a free 11-week course by Alexey Grigorev at DataTalks.Club "
    "where you build an LLM application with vector search, agentic RAG, "
    "evaluation and monitoring. Start self-paced today, certificate in the live cohort."
)


def set_llm_zoomcamp_summary(apps, schema_editor):
    Course = apps.get_model("courses", "Course")
    Course.objects.filter(slug="llm-zoomcamp", hero_summary="").update(
        hero_summary=LLM_ZOOMCAMP_SUMMARY
    )


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0083_shared_lesson_file_links"),
    ]

    operations = [
        migrations.AddField(
            model_name="course",
            name="hero_summary",
            field=models.TextField(
                blank=True,
                db_default="",
                default="",
                help_text=(
                    "Optional answer-first summary, one or two sentences, drawn "
                    "under the lede on the course family page. Curated in the "
                    "database; never synced from the course repository."
                ),
            ),
        ),
        migrations.RunPython(set_llm_zoomcamp_summary, migrations.RunPython.noop),
    ]
