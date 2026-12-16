-- Run as the migration owner, in the application DB, after provisioning two fresh
-- non-owner login roles (kunkor_runtime and kunkor_operator) out of band. No secrets.
-- Apply after migrations (requires 0017); do not reuse roles with inherited privileges.
DO $$
BEGIN
    IF (SELECT count(*) FROM pg_catalog.pg_roles
        WHERE rolname IN ('kunkor_runtime', 'kunkor_operator')
          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) <> 2
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles r
                  ON r.oid = m.member WHERE r.rolname IN ('kunkor_runtime', 'kunkor_operator'))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_database d JOIN pg_catalog.pg_roles r
                  ON r.oid = d.datdba WHERE d.datname = current_database()
                    AND r.rolname IN ('kunkor_runtime', 'kunkor_operator'))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_roles r
                  ON r.oid = c.relowner WHERE r.rolname IN ('kunkor_runtime', 'kunkor_operator'))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_roles r
                  ON r.oid = n.nspowner WHERE r.rolname IN ('kunkor_runtime', 'kunkor_operator'))
       OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_roles r
                  ON r.oid = p.proowner WHERE r.rolname IN ('kunkor_runtime', 'kunkor_operator'))
    THEN
        RAISE EXCEPTION 'Fresh unprivileged runtime and operator roles are required';
    END IF;
END;
$$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC, kunkor_runtime, kunkor_operator;
GRANT USAGE ON SCHEMA public TO kunkor_runtime, kunkor_operator;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM kunkor_runtime, kunkor_operator;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM kunkor_runtime, kunkor_operator;
REVOKE ALL ON FUNCTION public.execute_student_retention_erasure(uuid, int, text)
    FROM PUBLIC, kunkor_runtime;

GRANT SELECT, INSERT, UPDATE ON public.students, public.intake_sessions,
    public.outbox_events, public.idempotency_keys, public.feature_flags TO kunkor_runtime;

REVOKE ALL ON TABLE public.ai_daily_usage, public.ai_token_reservations FROM PUBLIC;
-- Remove any column grants too before reapplying the ledger allowlists.
REVOKE ALL (usage_day, scope_key, attempts, reserved_usd, accounted_tokens)
    ON public.ai_daily_usage FROM PUBLIC, kunkor_runtime, kunkor_operator;
REVOKE ALL (attempt_id, student_id, usage_day, reserved_tokens, actual_tokens)
    ON public.ai_token_reservations FROM PUBLIC, kunkor_runtime, kunkor_operator;
GRANT SELECT (usage_day, scope_key, attempts, reserved_usd, accounted_tokens),
    INSERT (usage_day, scope_key, attempts, reserved_usd, accounted_tokens),
    UPDATE (attempts, reserved_usd, accounted_tokens) ON public.ai_daily_usage TO kunkor_runtime;
GRANT SELECT (attempt_id, student_id, usage_day, reserved_tokens, actual_tokens),
    INSERT (attempt_id, student_id, usage_day, reserved_tokens), UPDATE (actual_tokens)
    ON public.ai_token_reservations TO kunkor_runtime;

GRANT SELECT, INSERT ON public.study_plans, public.study_plan_items, public.daily_progress_logs,
    public.entitlements, public.audit_events TO kunkor_runtime;
GRANT UPDATE (status) ON public.study_plans TO kunkor_runtime;

-- The same FastAPI process serves owner-admin routes. HTTP authorization remains
-- mandatory; the runtime role cannot substitute for the separate erasure operator.
GRANT SELECT, INSERT, UPDATE ON public.books, public.chapters, public.lessons,
    public.page_sections, public.content_licenses TO kunkor_runtime;
GRANT SELECT ON public.curricula, public.subjects, public.editions, public.questions,
    public.v_published_books, public.v_published_chapters, public.v_published_lessons,
    public.v_content_units, public.v_trusted_content_units, public.v_content_unit_license_refs
    TO kunkor_runtime;
-- FOR SHARE takes a row lock and requires UPDATE on at least one column.
GRANT UPDATE (id) ON public.editions TO kunkor_runtime;
GRANT DELETE ON public.content_licenses TO kunkor_runtime;
GRANT SELECT, INSERT ON public.content_audit_events TO kunkor_runtime;

GRANT INSERT (student_id, authorized_by, authorization_token_hash,
              inactivity_cutoff_days, expires_at), SELECT (id)
    ON public.retention_erasure_authorizations TO kunkor_operator;
GRANT EXECUTE ON FUNCTION public.execute_student_retention_erasure(uuid, int, text)
    TO kunkor_operator;
-- The operator already holds INSERT on the ledger; the tampering trigger only
-- protects ledger rows, so it must not be callable as a generic bypass.
REVOKE ALL ON FUNCTION public.prevent_retention_auth_tampering() FROM PUBLIC, kunkor_operator;
REVOKE ALL ON FUNCTION public.retention_digest_matches(bytea, bytea) FROM PUBLIC, kunkor_operator;
