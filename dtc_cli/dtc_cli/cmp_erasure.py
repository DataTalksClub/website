"""Exact-email erasure in the retained legacy CMP database.

The Course Management Platform (CMP) stopped serving on 2026-12-12 and its
repository is archived, but its ``cmp`` database is kept. No CMP application
can run its Django erasure anymore, so this module carries that erasure as SQL
and runs it through ``psql`` with the operator's database access.

The CMP database declares every foreign key ``NO ACTION``, so Django's
``on_delete`` rules are reproduced here explicitly. The behavior follows CMP's
own erasure (``accounts/personal_data_erasure.py`` in the archived repo):

* the subject is every account whose primary address or any allauth address is
  the exact address, plus every course registration with that address;
* staff accounts and accounts that created system project evaluations
  (``PROTECT``) block the erasure;
* account-linked records that use another address block it unless the
  operator passes ``--allow-other-addresses``. Account-linked registrations
  with another address are then kept with their account link cleared, as CMP's
  ``SET_NULL`` does;
* registrations referred by an erased registration are kept and detached
  instead of cascading to another person's registration.

The erasure also covers what CMP left behind: Datamailer contact and outbox
events about the person, Django sessions of the account, and the wrapped
leaderboard entry. After the deletions every remaining text or JSON value that
names the exact address is redacted, and apply fails unless a full scan finds
no remaining mention.

Every run is one transaction. Preview and verify roll back. Apply commits only
if the plan still matches the preview digest and nothing remains.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shlex
import subprocess
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

PSQL_ENV = "DTC_CMP_PSQL"
REDACTED = "erased@redacted.invalid"
_SESSION_KEY = re.compile(r"[a-z0-9]{8,64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RESULT_PREFIX = "DTC_RESULT "
_ERROR = re.compile(r"DTC_ERROR ([a-z_]+)(?::\s*(.*))?")


class CmpErasureError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def exact_email(value: str) -> str:
    email = value.strip().lower()
    if (
        len(email) > 254
        or email.count("@") != 1
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
        or any(ord(ch) < 32 for ch in email)
    ):
        raise CmpErasureError("invalid_email", "Supply one valid email address.")
    return email


def mention_pattern(email: str) -> str:
    """Postgres ARE that finds the address as a whole token in any text.

    ``bob@example.com`` must not match ``jimbob@example.com`` or
    ``bob@example.com.au``. The groups keep the delimiters for redaction.
    """
    escaped = "".join(ch if ch.isalnum() else "\\" + ch for ch in email)
    return f"(^|[^a-z0-9._%+-]){escaped}($|[^a-z0-9.-]|\\.$|\\.[^a-z0-9-])"


def _hex(value: str) -> str:
    return value.encode("utf-8").hex()


def _lit(value: str) -> str:
    """SQL text literal of arbitrary UTF-8 without quoting rules."""
    return f"convert_from(decode('{_hex(value)}', 'hex'), 'UTF8')"


# Selectors fill ``_ids(tbl, id)``. Each runs after the selectors it names.
_SELECTORS: tuple[tuple[str, str], ...] = (
    (
        "accounts_customuser",
        "select id::text from accounts_customuser where lower(btrim(email)) = {e}"
        " or id in (select user_id from account_emailaddress where lower(btrim(email)) = {e})",
    ),
    (
        "account_emailaddress",
        "select id::text from account_emailaddress where user_id in {ids:accounts_customuser}"
        " or lower(btrim(email)) = {e}",
    ),
    (
        "account_emailconfirmation",
        "select id::text from account_emailconfirmation"
        " where email_address_id in {ids:account_emailaddress}",
    ),
    (
        "courses_courseregistration",
        "select id::text from courses_courseregistration"
        " where lower(btrim(email_normalized)) = {e} or lower(btrim(email)) = {e}",
    ),
    (
        "courses_enrollment",
        "select id::text from courses_enrollment where student_id in {ids:accounts_customuser}",
    ),
    (
        "courses_submission",
        "select id::text from courses_submission where student_id in {ids:accounts_customuser}"
        " or enrollment_id in {ids:courses_enrollment}",
    ),
    (
        "courses_answer",
        "select id::text from courses_answer where submission_id in {ids:courses_submission}",
    ),
    (
        "courses_projectsubmission",
        "select id::text from courses_projectsubmission"
        " where student_id in {ids:accounts_customuser}"
        " or enrollment_id in {ids:courses_enrollment}",
    ),
    (
        "courses_peerreview",
        "select id::text from courses_peerreview"
        " where submission_under_evaluation_id in {ids:courses_projectsubmission}"
        " or reviewer_id in {ids:courses_projectsubmission}",
    ),
    (
        "courses_criteriaresponse",
        "select id::text from courses_criteriaresponse where review_id in {ids:courses_peerreview}",
    ),
    (
        "courses_projectevaluationscore",
        "select id::text from courses_projectevaluationscore"
        " where submission_id in {ids:courses_projectsubmission}",
    ),
    (
        "courses_projectvote",
        "select id::text from courses_projectvote where submission_id in"
        " {ids:courses_projectsubmission} or voter_id in {ids:accounts_customuser}",
    ),
    (
        "courses_systemprojectevaluation",
        "select id::text from courses_systemprojectevaluation"
        " where submission_id in {ids:courses_projectsubmission}",
    ),
    (
        "courses_systemevaluationcriteriaresponse",
        "select id::text from courses_systemevaluationcriteriaresponse"
        " where evaluation_id in {ids:courses_systemprojectevaluation}",
    ),
    (
        "courses_leaderboardcomplaint",
        "select id::text from courses_leaderboardcomplaint"
        " where enrollment_id in {ids:courses_enrollment}",
    ),
    (
        "courses_userwrappedstatistics",
        "select id::text from courses_userwrappedstatistics"
        " where user_id in {ids:accounts_customuser}",
    ),
    (
        "accounts_token",
        "select key::text from accounts_token where user_id in {ids:accounts_customuser}",
    ),
    (
        "socialaccount_socialaccount",
        "select id::text from socialaccount_socialaccount"
        " where user_id in {ids:accounts_customuser}",
    ),
    (
        "socialaccount_socialtoken",
        "select id::text from socialaccount_socialtoken"
        " where account_id in {ids:socialaccount_socialaccount}",
    ),
    (
        "accounts_customuser_groups",
        "select id::text from accounts_customuser_groups"
        " where customuser_id in {ids:accounts_customuser}",
    ),
    (
        "accounts_customuser_user_permissions",
        "select id::text from accounts_customuser_user_permissions"
        " where customuser_id in {ids:accounts_customuser}",
    ),
    (
        "django_admin_log",
        "select id::text from django_admin_log where user_id in {ids:accounts_customuser}",
    ),
    (
        "courses_applicationnotification",
        "select id::text from courses_applicationnotification"
        " where registration_id in {ids:courses_courseregistration}"
        " or lower(btrim(recipient)) = {e}",
    ),
    (
        "courses_referralreward",
        "select id::text from courses_referralreward"
        " where referred_id in {ids:courses_courseregistration}"
        " or referrer_id in {ids:courses_courseregistration}",
    ),
    (
        "data_datamailercontactevent",
        "select id::text from data_datamailercontactevent"
        " where lower(btrim(email)) = {e} or payload::text ~* {pat}",
    ),
    (
        "data_datamaileroutboxevent",
        "select id::text from data_datamaileroutboxevent where payload::text ~* {pat}"
        " or (jsonb_typeof(payload) = 'object'"
        " and payload->>'user_id' in (select id from _ids where tbl = 'accounts_customuser'))",
    ),
)

# Children before parents. ``accounts_token`` is keyed by ``key``.
_DELETE_ORDER: tuple[tuple[str, str], ...] = (
    ("django_session", "session_key"),
    ("courses_referralreward", "id"),
    ("courses_applicationnotification", "id"),
    ("courses_criteriaresponse", "id"),
    ("courses_peerreview", "id"),
    ("courses_projectevaluationscore", "id"),
    ("courses_projectvote", "id"),
    ("courses_systemevaluationcriteriaresponse", "id"),
    ("courses_systemprojectevaluation", "id"),
    ("courses_projectsubmission", "id"),
    ("courses_answer", "id"),
    ("courses_submission", "id"),
    ("courses_leaderboardcomplaint", "id"),
    ("courses_enrollment", "id"),
    ("courses_userwrappedstatistics", "id"),
    ("accounts_token", "key"),
    ("socialaccount_socialtoken", "id"),
    ("socialaccount_socialaccount", "id"),
    ("account_emailconfirmation", "id"),
    ("account_emailaddress", "id"),
    ("accounts_customuser_groups", "id"),
    ("accounts_customuser_user_permissions", "id"),
    ("django_admin_log", "id"),
    ("courses_courseregistration", "id"),
    ("accounts_customuser", "id"),
    ("data_datamailercontactevent", "id"),
    ("data_datamaileroutboxevent", "id"),
)


def _ids(label: str) -> str:
    cast = "" if label in {"accounts_token", "django_session"} else "::bigint"
    return f"(select id{cast} from _ids where tbl = '{label}')"


def _fill(template: str) -> str:
    out = template.replace("{e}", "(select e from _p)").replace("{pat}", "(select pat from _p)")
    return re.sub(r"\{ids:([a-z_]+)\}", lambda m: _ids(m.group(1)), out)


_RESIDUAL_SCAN = r"""
DO $dtc$
DECLARE r record; pk text; n bigint; pat text := (select pat from _p);
BEGIN
  FOR r IN
    SELECT c.table_name::text AS t, c.column_name::text AS c, c.data_type::text AS dt
    FROM information_schema.columns c
    JOIN information_schema.tables tb USING (table_schema, table_name)
    WHERE c.table_schema = 'public' AND tb.table_type = 'BASE TABLE'
      AND c.data_type IN ('text', 'character varying', 'character', 'json', 'jsonb')
      AND c.table_name <> 'django_migrations'
    ORDER BY 1, 2
  LOOP
    SELECT a.attname INTO pk FROM pg_index i
      JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
      WHERE i.indrelid = format('public.%I', r.t)::regclass AND i.indisprimary;
    EXECUTE format(
      'SELECT count(*) FROM public.%I WHERE %I::text ~* $1'
      ' AND %I::text NOT IN (SELECT id FROM _ids WHERE tbl = $2)',
      r.t, r.c, coalesce(pk, r.c)) INTO n USING pat, r.t;
    IF n > 0 THEN INSERT INTO _residual VALUES (r.t || '.' || r.c, n, r.t, r.c, r.dt); END IF;
  END LOOP;
END $dtc$;
"""

_REDACT = r"""
DO $dtc$
DECLARE r record; pat text := (select pat from _p); n bigint;
BEGIN
  FOR r IN SELECT t, c, dt FROM _residual ORDER BY 1, 2 LOOP
    EXECUTE format(
      'UPDATE public.%I SET %I = regexp_replace(%I::text, $1, $2, ''gi'')::%s WHERE %I::text ~* $1',
      r.t, r.c, r.c, CASE WHEN r.dt IN ('json', 'jsonb') THEN r.dt ELSE 'text' END, r.c)
      USING pat, '\1' || $$__REDACTED__$$ || '\2';
    GET DIAGNOSTICS n = ROW_COUNT;
    INSERT INTO _changed VALUES ('redacted:' || r.t || '.' || r.c, n);
  END LOOP;
END $dtc$;
"""


@dataclass(frozen=True)
class SqlRequest:
    email: str
    mode: str  # plan | apply | verify
    session_keys: tuple[str, ...] = ()
    expected_digest: str = ""
    allow_other_addresses: bool = False


def build_sql(req: SqlRequest) -> str:
    if req.mode not in {"plan", "apply", "verify"}:
        raise ValueError(req.mode)
    for key in req.session_keys:
        if not _SESSION_KEY.fullmatch(key):
            raise CmpErasureError("invalid_session_key", "Unexpected session key format.")
    if req.mode == "apply" and not _DIGEST.fullmatch(req.expected_digest):
        raise CmpErasureError("invalid_preview", "Supply the plan digest from preview.")
    email = exact_email(req.email)
    lines = [
        "\\set ON_ERROR_STOP 1",
        "\\pset pager off",
        "BEGIN;",
        "SET LOCAL lock_timeout = '10s';",
        "SET LOCAL statement_timeout = '15min';",
        "SET LOCAL search_path = public, pg_temp;",
        f"CREATE TEMP TABLE _p ON COMMIT DROP AS SELECT {_lit(email)} AS e,"
        f" {_lit(mention_pattern(email))} AS pat;",
        "CREATE TEMP TABLE _ids (tbl text NOT NULL, id text NOT NULL) ON COMMIT DROP;",
        "CREATE TEMP TABLE _residual (k text, n bigint, t text, c text, dt text) ON COMMIT DROP;",
        "CREATE TEMP TABLE _changed (k text, n bigint) ON COMMIT DROP;",
    ]
    if req.mode == "verify":
        lines += [
            _RESIDUAL_SCAN,
            "SELECT 'DTC_RESULT ' || json_build_object("
            "'scope', 'cmp_database',"
            " 'accounts', (SELECT count(*) FROM accounts_customuser"
            "   WHERE lower(btrim(email)) = (SELECT e FROM _p)),"
            " 'email_addresses', (SELECT count(*) FROM account_emailaddress"
            "   WHERE lower(btrim(email)) = (SELECT e FROM _p)),"
            " 'registrations', (SELECT count(*) FROM courses_courseregistration"
            "   WHERE lower(btrim(email_normalized)) = (SELECT e FROM _p)"
            "   OR lower(btrim(email)) = (SELECT e FROM _p)),"
            " 'remaining_mentions', (SELECT coalesce(json_object_agg(k, n ORDER BY k), '{}')"
            "   FROM _residual))::text;",
            "ROLLBACK;",
        ]
        return "\n".join(lines) + "\n"

    for label, template in _SELECTORS:
        lines.append(f"INSERT INTO _ids SELECT '{label}', x.id FROM ({_fill(template)}) AS x(id);")
    if req.session_keys:
        values = ",".join(f"('django_session','{k}')" for k in sorted(set(req.session_keys)))
        lines.append(
            f"INSERT INTO _ids SELECT v.tbl, v.id FROM (VALUES {values}) AS v(tbl, id)"
            " WHERE v.id IN (SELECT session_key FROM django_session);"
        )
    users = _ids("accounts_customuser")
    regs = _ids("courses_courseregistration")
    lines += [
        "CREATE TEMP TABLE _plan ON COMMIT DROP AS SELECT"
        " (SELECT coalesce(json_object_agg(tbl, n ORDER BY tbl), '{}') FROM"
        "   (SELECT tbl, count(*) AS n FROM _ids GROUP BY tbl) s) AS counts,"
        " (SELECT encode(sha256(convert_to(coalesce(string_agg(tbl || ':' || id, ','"
        "   ORDER BY tbl, id), ''), 'UTF8')), 'hex') FROM _ids) AS digest,"
        f" (SELECT count(*) FROM accounts_customuser WHERE id IN {users}"
        "   AND (is_staff OR is_superuser)) AS staff_accounts,"
        f" (SELECT count(*) FROM courses_systemprojectevaluation WHERE created_by_id IN {users})"
        "   AS protected_evaluations,"
        f" (SELECT count(*) FROM accounts_customuser WHERE id IN {users}"
        "   AND lower(btrim(email)) <> (SELECT e FROM _p)) AS other_primary_addresses,"
        f" (SELECT count(*) FROM account_emailaddress WHERE user_id IN {users}"
        "   AND lower(btrim(email)) <> (SELECT e FROM _p)) AS other_account_addresses,"
        f" (SELECT count(*) FROM courses_courseregistration WHERE user_id IN {users}"
        f"   AND id NOT IN {regs}) AS other_address_registrations,"
        f" (SELECT count(*) FROM courses_courseregistration WHERE id IN {regs}"
        f"   AND user_id IS NOT NULL AND user_id NOT IN {users})"
        "   AS registrations_of_other_accounts,"
        f" (SELECT count(*) FROM courses_courseregistration WHERE referred_by_id IN {regs}"
        f"   AND id NOT IN {regs}) AS referred_registrations_detached,"
        f" (SELECT coalesce(json_agg(id ORDER BY id), '[]') FROM accounts_customuser"
        f"   WHERE id IN {users}) AS user_ids,"
        # A CMP process that is still connected could write the person back.
        " (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
        "   AND pid <> pg_backend_pid() AND backend_type = 'client backend')"
        "   AS other_connections;",
    ]
    if req.mode == "apply":
        allow = "true" if req.allow_other_addresses else "false"
        lines += [
            "DO $dtc$ DECLARE p record; BEGIN SELECT * INTO p FROM _plan;"
            f" IF p.digest <> '{req.expected_digest}' THEN"
            "   RAISE EXCEPTION 'DTC_ERROR stale_preview: the matches changed, run preview again';"
            " END IF;"
            " IF p.other_connections > 0 THEN"
            "   RAISE EXCEPTION 'DTC_ERROR cmp_in_use: other clients are connected to the"
            " cmp database; stop the remaining CMP processes first';"
            " END IF;"
            " IF p.staff_accounts > 0 OR p.protected_evaluations > 0 THEN"
            "   RAISE EXCEPTION"
            "   'DTC_ERROR protected_account: a matched account needs staff review';"
            " END IF;"
            " IF NOT " + allow + " AND (p.other_primary_addresses + p.other_account_addresses"
            "   + p.other_address_registrations + p.registrations_of_other_accounts) > 0 THEN"
            "   RAISE EXCEPTION 'DTC_ERROR other_address_records_present:"
            " records with other addresses exist, review them first';"
            " END IF; END $dtc$;",
            # SET_NULL and detach paths keep other people's rows.
            f"WITH u AS (UPDATE courses_courseregistration SET referred_by_id = NULL"
            f" WHERE referred_by_id IN {regs} AND id NOT IN {regs} RETURNING 1)"
            " INSERT INTO _changed"
            " SELECT 'detached:courses_courseregistration.referred_by', count(*) FROM u;",
            f"WITH u AS (UPDATE courses_courseregistration SET user_id = NULL"
            f" WHERE user_id IN {users} AND id NOT IN {regs} RETURNING 1)"
            " INSERT INTO _changed"
            " SELECT 'detached:courses_courseregistration.user', count(*) FROM u;",
        ]
        for column in ("reporter_id", "resolved_by_id"):
            lines.append(
                f"WITH u AS (UPDATE courses_leaderboardcomplaint SET {column} = NULL"
                f" WHERE {column} IN {users}"
                f" AND id NOT IN {_ids('courses_leaderboardcomplaint')} RETURNING 1)"
                f" INSERT INTO _changed SELECT 'detached:courses_leaderboardcomplaint.{column}',"
                " count(*) FROM u;"
            )
        for table, key in _DELETE_ORDER:
            lines.append(
                f"WITH d AS (DELETE FROM {table} WHERE {key}::text IN"
                f" (SELECT id FROM _ids WHERE tbl = '{table}') RETURNING 1)"
                f" INSERT INTO _changed SELECT 'deleted:{table}', count(*) FROM d;"
            )
        lines += [
            "WITH u AS (UPDATE courses_wrappedstatistics w SET leaderboard = ("
            "   SELECT coalesce(jsonb_agg(x.e ORDER BY x.o), '[]'::jsonb)"
            "   FROM jsonb_array_elements(w.leaderboard) WITH ORDINALITY AS x(e, o)"
            "   WHERE NOT (jsonb_typeof(x.e) = 'object' AND x.e->>'student_id' IN"
            "     (SELECT id FROM _ids WHERE tbl = 'accounts_customuser')))"
            " WHERE jsonb_typeof(w.leaderboard) = 'array' AND EXISTS ("
            "   SELECT 1 FROM jsonb_array_elements(w.leaderboard) AS y(e)"
            "   WHERE jsonb_typeof(y.e) = 'object' AND y.e->>'student_id' IN"
            "     (SELECT id FROM _ids WHERE tbl = 'accounts_customuser')) RETURNING 1)"
            " INSERT INTO _changed"
            " SELECT 'removed:courses_wrappedstatistics.leaderboard', count(*) FROM u;",
            _RESIDUAL_SCAN,
            # Two passes: adjacent mentions share a delimiter, so one pass can
            # leave the second of a pair.
            _REDACT.replace("__REDACTED__", REDACTED),
            "TRUNCATE _residual;",
            _RESIDUAL_SCAN,
            _REDACT.replace("__REDACTED__", REDACTED),
            "TRUNCATE _residual;",
            _RESIDUAL_SCAN,
            "DO $dtc$ BEGIN IF EXISTS (SELECT 1 FROM _residual)"
            " OR EXISTS (SELECT 1 FROM accounts_customuser"
            "   WHERE lower(btrim(email)) = (SELECT e FROM _p))"
            " OR EXISTS (SELECT 1 FROM account_emailaddress"
            "   WHERE lower(btrim(email)) = (SELECT e FROM _p))"
            " OR EXISTS (SELECT 1 FROM courses_courseregistration"
            "   WHERE lower(btrim(email_normalized)) = (SELECT e FROM _p)"
            "   OR lower(btrim(email)) = (SELECT e FROM _p))"
            " THEN RAISE EXCEPTION 'DTC_ERROR matches_remain: matches remain after apply';"
            " END IF; END $dtc$;",
            "SELECT 'DTC_RESULT ' || json_build_object('scope', 'cmp_database', 'applied', true,"
            " 'changed', (SELECT coalesce(json_object_agg(k, n ORDER BY k), '{}') FROM"
            "   (SELECT k, sum(n) AS n FROM _changed GROUP BY k HAVING sum(n) > 0) s))::text;",
            "COMMIT;",
        ]
        return "\n".join(lines) + "\n"

    lines += [
        _RESIDUAL_SCAN,
        "SELECT 'DTC_RESULT ' || json_build_object('scope', 'cmp_database',"
        " 'counts', counts, 'digest', digest, 'user_ids', user_ids,"
        " 'blockers', json_build_object('staff_accounts', staff_accounts,"
        "   'protected_evaluations', protected_evaluations),"
        " 'other_address_records', json_build_object("
        "   'other_primary_addresses', other_primary_addresses,"
        "   'other_account_addresses', other_account_addresses,"
        "   'other_address_registrations', other_address_registrations,"
        "   'registrations_of_other_accounts', registrations_of_other_accounts),"
        " 'referred_registrations_detached', referred_registrations_detached,"
        " 'other_connections', other_connections,"
        " 'mentions_to_redact', (SELECT coalesce(json_object_agg(k, n ORDER BY k), '{}')"
        "   FROM _residual))::text FROM _plan;",
        "ROLLBACK;",
    ]
    return "\n".join(lines) + "\n"


def psql_command(environ: dict[str, str] | None = None) -> list[str]:
    raw = (environ if environ is not None else os.environ).get(PSQL_ENV, "").strip()
    if not raw:
        raise CmpErasureError(
            "transport_missing",
            f"Set {PSQL_ENV} to a command that runs psql against the retained cmp"
            " database and reads SQL from stdin (see _docs/runbooks/privacy-erasure.md).",
        )
    return [*shlex.split(raw), "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]


def run_sql(command: Sequence[str], sql: str, *, timeout: int = 1800) -> dict[str, Any]:
    proc = subprocess.run(  # noqa: S603 - operator-configured transport
        list(command), input=sql, capture_output=True, text=True, timeout=timeout, check=False
    )
    match = _ERROR.search(proc.stderr or "")
    if match:
        raise CmpErasureError(match.group(1), match.group(2) or match.group(1))
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or ["no stderr"]
        raise CmpErasureError("psql_failed", f"psql exited {proc.returncode}: {tail[0][:300]}")
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith(_RESULT_PREFIX):
            return json.loads(line[len(_RESULT_PREFIX) :])
    raise CmpErasureError("no_result", "psql returned no result line.")


def decode_session_user(data: str) -> str | None:
    """Return ``_auth_user_id`` from a Django DB session payload, unverified.

    The signature is not checked: the question is only whose session it is.
    Handles the signed ``[.]b64[:ts:sig]`` format and the pre-3.1 base64 one.
    """
    head = data.split(":", 1)[0]
    try:
        if head.startswith("."):
            raw = zlib.decompress(base64.urlsafe_b64decode(head[1:] + "=" * (-len(head[1:]) % 4)))
        else:
            raw = base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))
            if not raw.lstrip().startswith(b"{"):
                raw = base64.b64decode(data).split(b":", 1)[1]
        payload = json.loads(raw)
    except (binascii.Error, ValueError, zlib.error, IndexError):
        return None
    user = payload.get("_auth_user_id") if isinstance(payload, dict) else None
    return str(user) if user is not None else None


def session_keys_for(command: Sequence[str], user_ids: Iterable[int]) -> tuple[list[str], int]:
    """Stream sessions and return (keys of the users' sessions, undecodable count)."""
    wanted = {str(u) for u in user_ids}
    if not wanted:
        return [], 0
    sql = (
        "\\set ON_ERROR_STOP 1\n"
        "COPY (SELECT session_key, session_data FROM django_session) TO STDOUT;\n"
    )
    proc = subprocess.run(  # noqa: S603 - operator-configured transport
        list(command), input=sql, capture_output=True, text=True, timeout=1800, check=False
    )
    if proc.returncode != 0:
        raise CmpErasureError("psql_failed", "Reading sessions failed.")
    keys: list[str] = []
    undecodable = 0
    for line in proc.stdout.splitlines():
        key, _, data = line.partition("\t")
        user = decode_session_user(data)
        if user is None:
            undecodable += 1
        elif user in wanted:
            keys.append(key)
    return sorted(keys), undecodable


def preview_token(sql_digest: str, session_keys: Sequence[str]) -> str:
    return hashlib.sha256(f"{sql_digest}|{','.join(sorted(session_keys))}".encode()).hexdigest()


def preview(email: str, command: Sequence[str]) -> dict[str, Any]:
    first = run_sql(command, build_sql(SqlRequest(email, "plan")))
    keys, undecodable = session_keys_for(command, first["user_ids"])
    plan = run_sql(command, build_sql(SqlRequest(email, "plan", tuple(keys))))
    if plan["user_ids"] != first["user_ids"]:
        raise CmpErasureError("stale_preview", "The matches changed during preview. Run it again.")
    user_ids = plan.pop("user_ids")
    plan["accounts_matched"] = len(user_ids)
    plan["undecodable_sessions"] = undecodable
    plan["preview_token"] = preview_token(plan.pop("digest"), keys)
    plan["found"] = bool(plan["counts"])
    return plan


def apply(
    email: str,
    command: Sequence[str],
    *,
    token: str,
    allow_other_addresses: bool,
) -> dict[str, Any]:
    first = run_sql(command, build_sql(SqlRequest(email, "plan")))
    keys, _ = session_keys_for(command, first["user_ids"])
    plan = run_sql(command, build_sql(SqlRequest(email, "plan", tuple(keys))))
    if preview_token(plan["digest"], keys) != token:
        raise CmpErasureError("stale_preview", "The matches changed. Run preview again.")
    return run_sql(
        command,
        build_sql(
            SqlRequest(
                email,
                "apply",
                tuple(keys),
                expected_digest=plan["digest"],
                allow_other_addresses=allow_other_addresses,
            )
        ),
    )


def verify(email: str, command: Sequence[str]) -> dict[str, Any]:
    result = run_sql(command, build_sql(SqlRequest(email, "verify")))
    result["verified"] = not (
        result["accounts"]
        or result["email_addresses"]
        or result["registrations"]
        or result["remaining_mentions"]
    )
    return result
