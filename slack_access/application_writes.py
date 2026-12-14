"""Batch the verified Slack landing's application and profile writes on PostgreSQL."""

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Trim
from django.db.models.signals import post_save
from django.db.models.sql import InsertQuery

from accounts.identity_values import normalize_account_email
from courses.models.learner_profile import LearnerProfile

from . import request_details, services, shared_links
from .existing_member import trusted_memberships
from .models import Application, Decision, LinkedInEvidence, SharedLink


def _insert_from(instance, *, source, references=None):
    """Compile model defaults and insert values from the parent CTE's row."""
    references = references or {}
    cls = type(instance)
    quote = connection.ops.quote_name
    fields = [field for field in cls._meta.concrete_fields if not field.primary_key]
    value_fields = [field for field in fields if field.attname not in references]
    query = InsertQuery(cls)
    query.insert_values(value_fields, [instance])
    ((sql, params),) = query.get_compiler(using=connection.alias).as_sql()
    _, placeholders = sql.split(" VALUES (", 1)
    columns = [quote(field.column) for field in value_fields]
    columns.extend(quote(cls._meta.get_field(name).column) for name in references)
    values = ", ".join([placeholders.removesuffix(")"), *references.values()])
    return (
        f"INSERT INTO {quote(cls._meta.db_table)} ({', '.join(columns)}) "
        f"SELECT {values} FROM {source}",
        params,
    )


def eligible_applicant(user, sponsor=None):
    """Primary-side eligibility for a new application, using the same policy checks as apply."""
    email = normalize_account_email(user.email)
    eligible = (
        get_user_model()
        .objects.filter(pk=user.pk, is_active=True)
        .alias(
            **services._standing_fields(email),
            current_email=Trim("email"),
            in_slack=Exists(trusted_memberships(OuterRef("pk"))),
            has_application=Exists(Application.objects.filter(user_id=OuterRef("pk"))),
        )
        .filter(
            Q(
                current_email__iexact=email,
                verified=True,
                banned_member=False,
                banned_application=False,
                bad_identity=False,
                in_slack=False,
                has_application=False,
            )
        )
        .order_by()
        .values("pk")
    )
    if sponsor is not None:
        sponsor_row = (
            services._sponsor_rows(locked=True)
            .filter(Q(pk=sponsor.pk, present=True, banned_at__isnull=True, _deactivated=False))
            .exclude(user_id=user.pk)
        )
        eligible = eligible.filter(Exists(sponsor_row))
    return eligible


def _profile_writes(user, values):
    fields = {
        name: str(values[name] or "").strip()
        for name in request_details.SLACK_PROFILE_FIELDS
        if name in values
    }
    profile = LearnerProfile(
        user_id=user.pk, **{name: value for name, value in fields.items() if value}
    )
    table = connection.ops.quote_name(LearnerProfile._meta.db_table)
    insert, insert_params = _insert_from(profile, source="opened WHERE NOT prior_profile")
    assignments = []
    changes = []
    for name in fields:
        col = connection.ops.quote_name(name)
        # A nullable legacy blank keeps its stored representation if unchanged.
        assignments.append(f"{col} = CASE WHEN COALESCE(p.{col}, '') = %s THEN p.{col} ELSE %s END")
        changes.append(f"COALESCE(p.{col}, '') <> %s")
    update = (
        f"UPDATE {table} AS p SET {', '.join(assignments)} FROM opened "
        f"WHERE p.user_id = opened.user_id AND ({' OR '.join(changes)}) RETURNING p.*"
    )
    update_params = [value for value in fields.values() for _ in range(2)] + list(fields.values())
    return (
        f"updated_profile AS ({update}), "
        f"inserted_profile AS ({insert} ON CONFLICT (user_id) DO NOTHING RETURNING *)",
        [*update_params, *insert_params],
    )


def _restore_profile(user, values, row, field_names):
    existed, created, *profile_values = row
    if created is None:
        if not existed:
            # The profile was created by another writer after our snapshot.
            # Re-read it before applying this submission's fields.
            relation = LearnerProfile.user.field.remote_field
            if relation.is_cached(user):
                relation.delete_cached_value(user)
            request_details.save_profile(user, values)
        return
    profile = LearnerProfile.from_db(connection.alias, field_names, profile_values)
    LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
    # Keep the cache invalidators that normally run on the ORM save path.
    post_save.send(
        sender=LearnerProfile,
        instance=profile,
        created=created,
        raw=False,
        using=connection.alias,
        update_fields=None if created else frozenset(values) & frozenset(field_names),
    )


def create_with_profile(user, values, sponsor, vouch_fields, vouch_answers):
    """Open the request and persist its related rows under the graph lock.

    The eligibility snapshot must start after acquiring the lock: a lock wait
    can outlast the preceding standby read or another graph writer's ban.
    Every write selects from the new application. Refusals fall back to the
    service's normal policy errors with no profile, evidence or decision write.
    """
    services._lock()
    eligible, eligibility_params = (
        eligible_applicant(user, sponsor).query.get_compiler(using=connection.alias).as_sql()
    )
    profile_table = connection.ops.quote_name(LearnerProfile._meta.db_table)
    application = Application(user_id=user.pk, sponsor=sponsor, **vouch_fields)
    if sponsor is not None:
        application.vouch_key = None
    app_sql, app_params = _insert_from(application, source="eligible")
    decision_sql, decision_params = _insert_from(
        Decision(actor=user, action="apply"), source="opened", references={"application_id": "id"}
    )
    evidence_sql, evidence_params = _insert_from(
        LinkedInEvidence(code=services._draw_code()),
        source="opened",
        references={"application_id": "id"},
    )
    profile_sql, profile_params = _profile_writes(user, values)
    links = shared_links.submitted_links(vouch_answers) if vouch_fields else []
    link_sql = ""
    link_params = []
    if links:
        table = connection.ops.quote_name(SharedLink._meta.db_table)
        rows = ", ".join(["(%s, %s)"] * len(links))
        link_sql = (
            f", shared_links AS (INSERT INTO {table} (application_id, kind, url) "
            f"SELECT opened.id, link.kind, link.url FROM opened CROSS JOIN (VALUES {rows}) "
            "AS link(kind, url))"
        )
        link_params = [value for link in links for value in link]
    profile_fields = LearnerProfile._meta.concrete_fields
    profile_columns = ", ".join(
        f"saved_profile.{connection.ops.quote_name(field.column)}" for field in profile_fields
    )
    sql = (
        "WITH eligible AS ("
        f"SELECT EXISTS(SELECT 1 FROM {profile_table} WHERE user_id = account.id) AS prior_profile "
        f"FROM ({eligible}) AS account(id)"
        f"), applied AS ({app_sql} ON CONFLICT (user_id) DO NOTHING RETURNING id, user_id), "
        "opened AS (SELECT applied.*, eligible.prior_profile FROM applied CROSS JOIN eligible), "
        f"recorded AS ({decision_sql}), "
        f"evidence AS ({evidence_sql} ON CONFLICT (code) DO NOTHING RETURNING id), "
        f"{profile_sql}{link_sql}, "
        "saved_profile AS (SELECT FALSE AS created, updated_profile.* FROM updated_profile "
        "UNION ALL SELECT TRUE, inserted_profile.* FROM inserted_profile) "
        "SELECT opened.id, EXISTS(SELECT 1 FROM evidence), opened.prior_profile, "
        f"saved_profile.created, {profile_columns} "
        "FROM opened LEFT JOIN saved_profile ON TRUE"
    )
    with connection.cursor() as cursor:
        cursor.execute(
            sql,
            [
                *eligibility_params,
                *app_params,
                *decision_params,
                *evidence_params,
                *profile_params,
                *link_params,
            ],
        )
        row = cursor.fetchone()
    if row is None:
        return None
    application.pk, has_evidence, *profile_row = row
    application.user = user
    application._state.adding = False
    application._state.db = connection.alias
    post_save.send(
        sender=Application,
        instance=application,
        created=True,
        raw=False,
        using=connection.alias,
        update_fields=None,
    )
    if not has_evidence:
        services._evidence(application, new=True)
    _restore_profile(user, values, profile_row, [field.attname for field in profile_fields])
    return application
