import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Exists, OuterRef, Q


def preserve_occurrence_rooms_and_create_series_rooms(apps, schema_editor):
    alias = schema_editor.connection.alias
    sessions = apps.get_model("event_qna", "EventQnaSession").objects.using(alias)
    questions = apps.get_model("event_qna", "EventQnaQuestion").objects.using(alias)
    invites = apps.get_model("event_qna", "EventQnaCohostInvite").objects.using(alias)
    cohort_hosts = apps.get_model("event_registrants", "EventCohort").objects.using(alias)
    events = apps.get_model("events", "Event").objects.using(alias)
    series = apps.get_model("events", "EventSeries").objects.using(alias)

    # Older curated cohort hosts can predate native rooms. Their links still
    # need a room, while standalone imports keep their existing behavior.
    missing_owners = events.filter(
        status__in=("upcoming", "completed"),
        public_id__isnull=False,
        qna_session__isnull=True,
        cohort_link__hosts_cohort_qna=True,
    )
    _create_rooms(sessions, missing_owners.values_list("pk", flat=True), "event_id")

    defaults = []
    additional_hosts = []
    seen_series_ids = set()
    for event_id, series_id, public_id, status, event_level, series_level in (
        cohort_hosts.filter(hosts_cohort_qna=True)
        .order_by("pk")
        .values_list(
            "event_id",
            "event__event_series_id",
            "event__public_id",
            "event__status",
            "event__required_level",
            "event__event_series__required_level",
        )
    ):
        if (
            series_id in seen_series_ids
            or public_id is None
            or status not in {"upcoming", "completed"}
            or event_level not in {0, series_level}
        ):
            additional_hosts.append(event_id)
        else:
            defaults.append(event_id)
            if series_id is not None:
                seen_series_ids.add(series_id)

    sessions.alias(
        has_questions=Exists(questions.filter(session_id=OuterRef("pk"))),
        has_invites=Exists(invites.filter(session_id=OuterRef("pk"))),
    ).filter(
        Q(state__in=("closed", "archived"))
        | Q(listed=False)
        | Q(allow_names=False)
        | Q(require_names=True)
        | ~Q(answered_placement="separate")
        | ~Q(default_sort="popular")
        | Q(expires_at__isnull=False)
        | ~Q(retention_days=365)
        | ~Q(backend_key="native")
        | Q(has_questions=True)
        | Q(has_invites=True)
    ).exclude(event_id__in=defaults).update(is_event_override=True)
    sessions.filter(event_id__in=additional_hosts).update(is_event_override=True)
    _create_rooms(sessions, series.values_list("pk", flat=True), "series_id")


def _create_rooms(sessions, owner_ids, owner_field):
    room_type = sessions.model
    batch = []
    for owner_id in owner_ids.iterator(chunk_size=500):
        batch.append(room_type(state="open", **{owner_field: owner_id}))
        if len(batch) == 500:
            sessions.bulk_create(batch, ignore_conflicts=True)
            batch.clear()
    sessions.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [
        ("event_qna", "0001_initial"),
        ("event_registrants", "0010_eventcohort"),
        ("events", "0004_provisional_eventseries_visibility"),
    ]

    operations = [
        migrations.AlterField(
            model_name="eventqnasession",
            name="event",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="qna_session",
                to="events.event",
            ),
        ),
        migrations.AddField(
            model_name="eventqnasession",
            name="series",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="qna_session",
                to="events.eventseries",
            ),
        ),
        migrations.AddField(
            model_name="eventqnasession",
            name="is_event_override",
            # Old application replicas continue inserting occurrence rooms
            # during the rollout and after a supported image rollback.
            field=models.BooleanField(default=False, db_default=False),
        ),
        migrations.AddConstraint(
            model_name="eventqnasession",
            constraint=models.CheckConstraint(
                condition=(
                    Q(event__isnull=False, series__isnull=True)
                    | Q(event__isnull=True, series__isnull=False, is_event_override=False)
                ),
                name="event_qna_exactly_one_owner",
            ),
        ),
        migrations.RunPython(preserve_occurrence_rooms_and_create_series_rooms),
    ]
