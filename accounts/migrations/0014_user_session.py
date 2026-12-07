import django.db.models.deletion
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.db import migrations, models
from django.utils import timezone


def _backfill_user_sessions(apps, schema_editor):
    db_alias = schema_editor.connection.alias
    Session = apps.get_model("sessions", "Session")
    User = apps.get_model("accounts", "User")
    UserSession = apps.get_model("accounts", "UserSession")

    decoder = SessionStore()
    decoded_pairs: list[tuple[int, str]] = []
    candidate_user_ids: set[int] = set()
    now = timezone.now()
    for session in (
        Session.objects.using(db_alias)
        .filter(expire_date__gt=now)
        .only("session_key", "session_data")
        .iterator(chunk_size=1000)
    ):
        try:
            data = decoder.decode(session.session_data)
        except Exception:
            continue
        raw_user_id = data.get("_auth_user_id")
        if raw_user_id is None:
            continue
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        decoded_pairs.append((user_id, session.session_key))
        candidate_user_ids.add(user_id)

    if not decoded_pairs:
        return

    existing_user_ids = set(
        User.objects.using(db_alias).filter(pk__in=candidate_user_ids).values_list("pk", flat=True)
    )
    rows = [
        UserSession(user_id=user_id, session_key=session_key)
        for user_id, session_key in decoded_pairs
        if user_id in existing_user_ids
    ]
    if rows:
        UserSession.objects.using(db_alias).bulk_create(
            rows,
            batch_size=500,
            ignore_conflicts=True,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0013_newsletter_reconcile_run"),
        ("sessions", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="UserSession",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("session_key", models.CharField(max_length=40, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tracked_sessions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["user", "session_key"],
                        name="accounts_usess_user_key_idx",
                    ),
                ],
            },
        ),
        migrations.RunPython(_backfill_user_sessions, migrations.RunPython.noop),
    ]
