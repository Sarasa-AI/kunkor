"""Non-superuser PostgreSQL role proof on an isolated, disposable database.

``scripts/runtime_roles.sql`` is a deployment artifact: it can only be validated by
provisioning fresh unprivileged login roles and asserting both what they *can* do
(the application's real query paths) and what they *must not* do (superuser, DDL,
and unauthorized table mutations).

Because this creates and drops roles, it is opt-in: it needs a disposable cluster
where the connecting user may ``CREATEROLE``. Set ``KUNKOR_ROLE_TEST_DSN`` to an
explicitly disposable admin DSN and ``KUNKOR_ROLE_TEST=1``. CI provisions a scratch
database for it; a plain local ``pytest`` run skips it rather than mutating a shared
server's role catalogue.
"""

import os
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from app.core.field_encryption import encrypt_field

REPO_API_DIR = Path(__file__).resolve().parents[1]
RUNTIME_ROLES_SQL = REPO_API_DIR / "scripts" / "runtime_roles.sql"

RUNTIME_ROLE = os.getenv("KUNKOR_RUNTIME_ROLE", "kunkor_runtime_probe")
OPERATOR_ROLE = os.getenv("KUNKOR_OPERATOR_ROLE", "kunkor_operator_probe")

ADMIN_DSN = os.getenv("KUNKOR_ROLE_TEST_DSN", "")


def _role_dsn(username: str, password: str) -> str:
    """Rebuild the admin DSN with a different login identity."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(ADMIN_DSN)
    params["user"] = username
    params["password"] = password
    return make_conninfo(**params)


pytestmark = pytest.mark.skipif(
    not (os.getenv("KUNKOR_ROLE_TEST") == "1" and ADMIN_DSN),
    reason="Role isolation test requires KUNKOR_ROLE_TEST=1 and KUNKOR_ROLE_TEST_DSN",
)


@contextmanager
def _admin():
    with psycopg.connect(ADMIN_DSN, autocommit=True, row_factory=dict_row) as conn:
        yield conn


def _purge_subject(student_id):
    """Remove a probe student and its dependent rows in a disposable database.

    The append-only triggers legitimately forbid exactly the deletes this cleanup
    needs, so they are disabled for the duration of the purge. Never do this outside
    a throwaway database.
    """
    with _admin() as conn:
        disabled = conn.execute(
            "SELECT tgname, tgrelid::regclass::text AS tbl FROM pg_trigger "
            "WHERE NOT tgisinternal "
            "AND tgrelid::regclass::text IN ("
            "'retention_erasure_authorizations', 'study_plans', 'study_plan_items', "
            "'daily_progress_logs', 'audit_events')"
        ).fetchall()
        for row in disabled:
            conn.execute(f'ALTER TABLE {row["tbl"]} DISABLE TRIGGER "{row["tgname"]}"')
        try:
            conn.execute(
                "DELETE FROM public.retention_erasure_authorizations WHERE student_id = %s",
                (student_id,),
            )
            conn.execute("DELETE FROM public.ai_daily_usage WHERE scope_key = %s",
                         (f"student:{student_id}",))
            conn.execute("DELETE FROM public.students WHERE id = %s", (student_id,))
        finally:
            for row in disabled:
                conn.execute(f'ALTER TABLE {row["tbl"]} ENABLE TRIGGER "{row["tgname"]}"')


@pytest.fixture(scope="module")
def provisioned_roles():
    """Create two fresh unprivileged login roles and apply the deployment grants."""
    runtime_pw, operator_pw = uuid4().hex, uuid4().hex
    with _admin() as conn:
        admin_identity = conn.execute("SELECT current_user AS u").fetchone()["u"]
        if admin_identity not in {RUNTIME_ROLE, OPERATOR_ROLE}:
            for role, password in ((RUNTIME_ROLE, runtime_pw), (OPERATOR_ROLE, operator_pw)):
                conn.execute(f'DROP ROLE IF EXISTS "{role}"')
                # CREATE ROLE cannot take bound parameters; the password is a
                # generated hex literal, so interpolate only that value.
                conn.execute(
                    f'CREATE ROLE "{role}" LOGIN PASSWORD '
                    f"'{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    f"NOREPLICATION NOBYPASSRLS"
                )
        sql = RUNTIME_ROLES_SQL.read_text(encoding="utf-8")
        # The script names the production roles; retarget it at the probe roles.
        sql = sql.replace("kunkor_runtime", RUNTIME_ROLE).replace(
            "kunkor_operator", OPERATOR_ROLE
        )
        conn.execute(sql)

    try:
        yield {"runtime": (RUNTIME_ROLE, runtime_pw), "operator": (OPERATOR_ROLE, operator_pw)}
    finally:
        with _admin() as conn:
            for role in (RUNTIME_ROLE, OPERATOR_ROLE):
                conn.execute(f'DROP OWNED BY "{role}" CASCADE')
                conn.execute(f'DROP ROLE IF EXISTS "{role}"')


def _as(role_password, statement, params=None):
    """Run one statement as a given role, returning rows or raising."""
    username, password = role_password
    with psycopg.connect(_role_dsn(username, password), row_factory=dict_row) as conn:
        conn.autocommit = True
        cur = conn.execute(statement) if params is None else conn.execute(statement, params)
        if cur.description is None:
            # Statements without a result set (INSERT without RETURNING, etc.).
            return []
        return cur.fetchall()


def _as_error(role_password, statement, params=None):
    with pytest.raises(psycopg.Error) as excinfo:
        _as(role_password, statement, params)
    return excinfo.value


def test_roles_are_not_superuser_or_privileged(provisioned_roles):
    for key in ("runtime", "operator"):
        rows = _as(
            provisioned_roles[key],
            "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname = current_user",
        )
        attrs = rows[0]
        assert attrs == {
            "rolsuper": False,
            "rolcreatedb": False,
            "rolcreaterole": False,
            "rolreplication": False,
            "rolbypassrls": False,
        }, (key, attrs)


def test_runtime_role_succeeds_on_application_write_paths(provisioned_roles):
    """The real request path must work with least-privilege grants."""
    runtime = provisioned_roles["runtime"]
    chat_id = int(uuid4().int % 900000000) + 100000000
    student = _as(
        runtime,
        "INSERT INTO public.students (telegram_chat_id, telegram_user_id) "
        "VALUES (%s, %s) RETURNING id",
        (chat_id, chat_id),
    )[0]["id"]

    _as(
        runtime,
        "INSERT INTO public.audit_events (student_id, action, resource_type, resource_id, "
        "metadata) VALUES (%s, 'student.identity.created', 'student', %s, '{}'::jsonb)",
        (student, str(student)),
    )
    intake_id = uuid4()
    _as(
        runtime,
        "INSERT INTO public.intake_sessions (id, student_id, slots_enc) VALUES (%s, %s, %s)",
        (intake_id, student, encrypt_field("intake_sessions", "slots", intake_id, {})),
    )
    plan_id = uuid4()
    _as(
        runtime,
        "INSERT INTO public.study_plans (id, student_id, stage_code, intake_slots_enc, "
        "raw_proposal_enc) VALUES (%s, %s, 'konkur', %s, %s)",
        (plan_id, student, encrypt_field("study_plans", "intake_slots", plan_id, {}),
         encrypt_field("study_plans", "raw_proposal", plan_id, {})),
    )
    _as(
        runtime,
        "INSERT INTO public.ai_daily_usage (usage_day, scope_key) VALUES (CURRENT_DATE, 'global') "
        "ON CONFLICT DO NOTHING",
    )
    # The one UPDATE the runtime legitimately performs on an append-only table:
    # superseding the active plan version, which is what a revision writes.
    _as(
        runtime,
        "UPDATE public.study_plans SET status = 'superseded' WHERE student_id = %s",
        (student,),
    )
    rows = _as(
        runtime, "SELECT status FROM public.study_plans WHERE student_id = %s", (student,)
    )
    assert rows[0]["status"] == "superseded"

    _purge_subject(student)


def test_runtime_role_is_denied_superuser_and_ddl(provisioned_roles):
    runtime = provisioned_roles["runtime"]
    assert _as_error(runtime, "CREATE TABLE public.rogue_table (id int)").sqlstate == "42501"
    # CREATE on schema public is revoked, so even a search_path shadow table fails.
    assert _as_error(runtime, "CREATE TABLE students (id int)").sqlstate == "42501"


def test_runtime_role_cannot_delete_or_mutate_unauthorized_tables(provisioned_roles):
    runtime = provisioned_roles["runtime"]
    # The runtime role never receives DELETE anywhere, and never receives UPDATE on
    # append-only history, so these must fail closed on privileges alone.
    for statement in (
        "DELETE FROM public.students",
        "DELETE FROM public.audit_events",
        "UPDATE public.audit_events SET action = 'forged'",
        "DELETE FROM public.daily_progress_logs",
        "UPDATE public.daily_progress_logs SET duration_spent_minutes = 0",
        "UPDATE public.daily_progress_logs SET student_notes_enc = student_notes_enc",
        "UPDATE public.study_plans SET raw_proposal_enc = raw_proposal_enc",
    ):
        assert _as_error(runtime, statement).sqlstate == "42501", statement


def test_runtime_role_cannot_read_or_execute_erasure_boundary(provisioned_roles):
    runtime = provisioned_roles["runtime"]
    assert _as_error(
        runtime, "SELECT count(*) FROM public.retention_erasure_authorizations"
    ).sqlstate == "42501"
    assert _as_error(
        runtime,
        "SELECT public.execute_student_retention_erasure(%s, 30, %s)",
        (str(uuid4()), "a" * 32),
    ).sqlstate == "42501"


def test_operator_role_files_authorization_but_cannot_tamper(provisioned_roles):
    operator = provisioned_roles["operator"]
    with _admin() as conn:
        chat_id = int(uuid4().int % 900000000) + 100000000
        student = conn.execute(
            "INSERT INTO public.students (telegram_chat_id, telegram_user_id, created_at, "
            "updated_at) VALUES (%s, %s, NOW() - INTERVAL '200 days', "
            "NOW() - INTERVAL '200 days') RETURNING id",
            (chat_id, chat_id),
        ).fetchone()["id"]

    auth_id = _as(
        operator,
        "INSERT INTO public.retention_erasure_authorizations (student_id, authorized_by, "
        "authorization_token_hash, inactivity_cutoff_days, expires_at) "
        "VALUES (%s, 'probe', %s, 30, NOW() + INTERVAL '15 minutes') RETURNING id",
        (student, "cd" * 32),
    )[0]["id"]
    assert auth_id is not None

    # Writing an authorization is the only ledger privilege it holds.
    assert _as_error(
        operator,
        "UPDATE public.retention_erasure_authorizations SET authorized_by = 'tampered' "
        "WHERE student_id = %s",
        (student,),
    ).sqlstate == "42501"
    assert _as_error(
        operator,
        "DELETE FROM public.retention_erasure_authorizations WHERE student_id = %s",
        (student,),
    ).sqlstate == "42501"
    # The operator is not a general reader either.
    assert _as_error(operator, "SELECT count(*) FROM public.students").sqlstate == "42501"

    _purge_subject(student)


def test_erasure_succeeds_as_operator_without_superuser(provisioned_roles):
    """End-to-end: a non-superuser operator can execute a real erasure."""
    operator = provisioned_roles["operator"]
    from scripts.student_retention import (
        create_retention_authorization,
        execute_student_erasure,
    )

    with _admin() as conn:
        chat_id = int(uuid4().int % 900000000) + 100000000
        student = conn.execute(
            "INSERT INTO public.students (telegram_chat_id, telegram_user_id, created_at, "
            "updated_at) VALUES (%s, %s, NOW() - INTERVAL '200 days', "
            "NOW() - INTERVAL '200 days') RETURNING id",
            (chat_id, chat_id),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO public.ai_daily_usage (usage_day, scope_key, attempts) "
            "VALUES (CURRENT_DATE, %s, 2)",
            (f"student:{student}",),
        )

    username, password = operator
    with psycopg.connect(_role_dsn(username, password), row_factory=dict_row) as conn:
        with conn.transaction():
            _, token = create_retention_authorization(
                conn, student, "role-probe-operator", retention_days=30
            )
            summary = execute_student_erasure(conn, student, 30, token)
        assert summary["students"] == 1
        assert summary["ai_daily_usage"] == 1

    with _admin() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM public.students WHERE id = %s", (student,)
        ).fetchone()["c"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM public.ai_daily_usage WHERE scope_key = %s",
            (f"student:{student}",),
        ).fetchone()["c"] == 0
