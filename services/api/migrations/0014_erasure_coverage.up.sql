-- 0014_erasure_coverage.up.sql
-- Closes the coverage and hardening gaps left open on the Stage 3 baseline
-- (docs/PHASE_6_SECURITY_REGISTER.md items 2, 3 and 4):
--   1. Student erasure never removed ai_daily_usage.scope_key = 'student:<uuid>',
--      leaving a stable per-student pseudo-identifier after the student row was gone.
--   2. Redacting audit_events during erasure was impossible: the append-only trigger
--      raised on every UPDATE, so a real student (who always owns a
--      student.identity.created event) could not be erased at all.
--   3. The token commitment compared digests with the SQL '=' operator (early-exit
--      compare) and several trigger bodies referenced relations without a schema
--      qualification, relying on search_path precedence.
--
-- Applied migrations are never rewritten; 0006 and 0012 stay byte-identical.

-- ---------------------------------------------------------------------------
-- 1. Constant-time digest comparison.
-- Digests are fixed-length 32-byte SHA-256 values. The loop accumulates the whole
-- XOR difference and never exits early, so the cost of the comparison does not
-- depend on where the two values first differ.
-- ---------------------------------------------------------------------------
CREATE FUNCTION public.retention_digest_matches(left_digest BYTEA, right_digest BYTEA)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
STRICT
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    accumulator INTEGER := 0;
BEGIN
    IF octet_length(left_digest) <> 32 OR octet_length(right_digest) <> 32 THEN
        RETURN FALSE;
    END IF;
    FOR i IN 0..31 LOOP
        accumulator := accumulator | (get_byte(left_digest, i) # get_byte(right_digest, i));
    END LOOP;
    RETURN accumulator = 0;
END;
$$;
REVOKE ALL ON FUNCTION public.retention_digest_matches(BYTEA, BYTEA) FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- 2. Authorization ledger: schema-qualified, plus the single DELETE the erasure
--    transaction needs so that no reusable credential is left behind.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.prevent_retention_auth_tampering()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- A row may only disappear inside the transaction that bound it, or together
    -- with such a binding for the same student (stale, never-used credentials).
    IF TG_OP = 'DELETE' THEN
        IF OLD.active_in_transaction_id = txid_current()
           OR EXISTS (
               SELECT 1 FROM public.retention_erasure_authorizations
               WHERE student_id = OLD.student_id
                 AND active_in_transaction_id = txid_current()
                 AND consumed_at IS NULL
                 AND expires_at >= NOW()
           )
        THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is an immutable audit log. DELETE is prohibited.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    IF TG_OP = 'INSERT' THEN
        -- Issue and execute share one lock order, including when the CLI does both.
        PERFORM 1 FROM public.students WHERE id = NEW.student_id FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Student not found for authorization.' USING ERRCODE = 'P0002';
        END IF;
        IF NEW.active_in_transaction_id IS NOT NULL THEN
            RAISE EXCEPTION 'active_in_transaction_id cannot be set on creation.'
                USING ERRCODE = '42501';
        END IF;
        IF NEW.consumed_at IS NOT NULL THEN
            RAISE EXCEPTION 'consumed_at cannot be set on creation.' USING ERRCODE = '42501';
        END IF;
        IF NEW.expires_at <= NOW() THEN
            RAISE EXCEPTION 'expires_at must be in the future.' USING ERRCODE = '22023';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF OLD.consumed_at IS NOT NULL THEN
            RAISE EXCEPTION 'Consumed authorizations are sealed. Replay and modification are prohibited.'
                USING ERRCODE = '42501';
        END IF;
        IF NEW.id <> OLD.id
           OR NEW.student_id <> OLD.student_id
           OR NEW.authorized_by <> OLD.authorized_by
           OR NEW.authorization_token_hash <> OLD.authorization_token_hash
           OR NEW.inactivity_cutoff_days <> OLD.inactivity_cutoff_days
           OR NEW.created_at <> OLD.created_at
           OR NEW.expires_at <> OLD.expires_at THEN
            RAISE EXCEPTION 'Authorization parameters are immutable once created.'
                USING ERRCODE = '42501';
        END IF;
        -- Transition A (activate): NULL -> txid_current(), still unconsumed.
        -- Transition B (consume): txid_current() -> NULL with consumed_at set.
        IF NOT (
            (OLD.active_in_transaction_id IS NULL
             AND NEW.active_in_transaction_id = txid_current()
             AND NEW.consumed_at IS NULL)
            OR
            (OLD.active_in_transaction_id = txid_current()
             AND NEW.active_in_transaction_id IS NULL
             AND NEW.consumed_at IS NOT NULL)
        ) THEN
            RAISE EXCEPTION 'Invalid authorization state transition or unauthorized transaction binding.'
                USING ERRCODE = '42501';
        END IF;
        RETURN NEW;
    END IF;

    RETURN NULL;
END;
$$;

-- ---------------------------------------------------------------------------
-- 3. Append-only guard: schema-qualified, and the erasure path is now genuinely
--    allowed to remove student-linked history and redact audit subjects.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.prevent_append_only_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- Only tables whose student_id is NOT NULL may be pruned by erasure, so the
    -- guard keys on the ownership of the row actually being removed.
    IF TG_OP = 'DELETE'
       AND TG_RELID IN (
           'public.daily_progress_logs'::regclass,
           'public.study_plans'::regclass,
           'public.study_plan_items'::regclass
       )
    THEN
        IF EXISTS (
            SELECT 1 FROM public.retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires an active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    -- The only sanctioned audit mutation is stripping subject linkage and payload
    -- during erasure; every other column must still compare equal.
    IF TG_OP = 'UPDATE' AND TG_RELID = 'public.audit_events'::regclass THEN
        IF (to_jsonb(NEW) - ARRAY['student_id', 'actor_user_id', 'resource_id',
                                  'metadata', 'request_id'])
           = (to_jsonb(OLD) - ARRAY['student_id', 'actor_user_id', 'resource_id',
                                    'metadata', 'request_id'])
           AND NEW.student_id IS NULL
           AND NEW.actor_user_id IS NULL
           AND NEW.resource_id IS NULL
           AND NEW.metadata = '{}'::jsonb
           AND NEW.request_id IS NULL
           AND EXISTS (
               SELECT 1 FROM public.retention_erasure_authorizations a
               WHERE a.student_id IN (OLD.student_id, OLD.actor_user_id)
                 AND a.active_in_transaction_id = txid_current()
                 AND a.consumed_at IS NULL
                 AND a.expires_at >= NOW()
           )
        THEN
            RETURN NEW;
        END IF;
    END IF;

    RAISE EXCEPTION 'Table % is append-only. UPDATE and DELETE operations are prohibited.',
        TG_TABLE_NAME
        USING ERRCODE = '42501';
END;
$$;

CREATE OR REPLACE FUNCTION public.prevent_study_plan_rewrite()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (
            SELECT 1 FROM public.retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires an active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    -- UPDATE: exactly the active -> superseded transition, nothing else.
    IF OLD.status = 'active'
       AND NEW.status = 'superseded'
       AND NEW.id = OLD.id
       AND NEW.student_id = OLD.student_id
       AND NEW.revision_no = OLD.revision_no
       AND NEW.stage_code = OLD.stage_code
       AND NEW.engine_version = OLD.engine_version
       AND NEW.rule_set_version = OLD.rule_set_version
       AND NEW.raw_proposal = OLD.raw_proposal
       AND NEW.intake_slots = OLD.intake_slots
       AND NEW.created_at = OLD.created_at
    THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'Table % is append-only. Superseded plan versions are immutable; only active -> superseded is permitted.',
        TG_TABLE_NAME
        USING ERRCODE = '42501';
END;
$$;

CREATE OR REPLACE FUNCTION public.prevent_study_plan_item_rewrite()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (
            SELECT 1 FROM public.retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires an active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;
    RAISE EXCEPTION 'Table % is append-only. Plan items are immutable; a revision writes new rows.',
        TG_TABLE_NAME
        USING ERRCODE = '42501';
END;
$$;

-- ---------------------------------------------------------------------------
-- 4. Erasure function: complete student-scoped coverage.
-- Every relation is schema-qualified, the token is compared in constant time,
-- and the quota advisory lock is taken first so it matches the reservation order.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.execute_student_retention_erasure(
    p_student_id UUID,
    p_retention_days INT,
    p_raw_authorization_token TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_student_exists BOOLEAN;
    v_latest_activity TIMESTAMPTZ;
    v_latest_progress TIMESTAMPTZ;
    v_actual_latest TIMESTAMPTZ;
    v_cutoff_time TIMESTAMPTZ;
    v_auth_id UUID;
    v_auth_cutoff INT;
    v_computed_hash BYTEA;
    v_count_usage BIGINT := 0;
    v_count_auth BIGINT := 0;
    v_count_audit BIGINT := 0;
    v_count_students INT := 0;
    v_count_sessions INT := 0;
    v_count_plans INT := 0;
    v_count_items INT := 0;
    v_count_logs INT := 0;
    v_count_outbox INT := 0;
    v_count_keys INT := 0;
    v_count_entitlements INT := 0;
    v_erased_summary JSONB;
BEGIN
    IF p_student_id IS NULL THEN
        RAISE EXCEPTION 'student_id cannot be null' USING ERRCODE = '22004';
    END IF;
    IF p_retention_days IS NULL OR p_retention_days < 0 THEN
        RAISE EXCEPTION 'retention_days must be non-negative' USING ERRCODE = '22023';
    END IF;
    IF p_raw_authorization_token IS NULL OR length(p_raw_authorization_token) < 32 THEN
        RAISE EXCEPTION 'Valid raw authorization token required (minimum 32 characters)'
            USING ERRCODE = '42501';
    END IF;

    v_computed_hash := sha256(convert_to(p_raw_authorization_token, 'UTF8'));

    -- Quota reservations take this advisory lock before touching usage counters.
    -- Taking it first here keeps a single lock order, so an erasure can never race
    -- a reservation into recreating counters for an identity that is being erased.
    PERFORM pg_advisory_xact_lock(110031, 5);

    SELECT TRUE, COALESCE(updated_at, created_at)
    INTO v_student_exists, v_latest_activity
    FROM public.students
    WHERE id = p_student_id
    FOR UPDATE;

    IF NOT COALESCE(v_student_exists, FALSE) THEN
        RAISE EXCEPTION 'Student % not found for erasure.', p_student_id USING ERRCODE = 'P0002';
    END IF;

    SELECT id, inactivity_cutoff_days
    INTO v_auth_id, v_auth_cutoff
    FROM public.retention_erasure_authorizations
    WHERE student_id = p_student_id
      AND CASE WHEN authorization_token_hash ~ '^[0-9a-f]{64}$' THEN
              public.retention_digest_matches(
                  decode(authorization_token_hash, 'hex'), v_computed_hash)
          ELSE FALSE END
      AND consumed_at IS NULL
      AND expires_at >= NOW()
    FOR UPDATE;

    IF v_auth_id IS NULL THEN
        RAISE EXCEPTION 'Unauthorized erasure: no valid, unexpired authorization token for student %.',
            p_student_id
            USING ERRCODE = '42501';
    END IF;
    IF p_retention_days < v_auth_cutoff THEN
        RAISE EXCEPTION 'Requested retention days (%) less than authorized cutoff (%).',
            p_retention_days, v_auth_cutoff
            USING ERRCODE = '42501';
    END IF;

    SELECT MAX(created_at) INTO v_latest_progress
    FROM public.daily_progress_logs
    WHERE student_id = p_student_id;

    v_actual_latest := v_latest_activity;
    IF v_latest_progress IS NOT NULL AND v_latest_progress > v_actual_latest THEN
        v_actual_latest := v_latest_progress;
    END IF;

    v_cutoff_time := NOW() - (p_retention_days || ' days')::INTERVAL;
    IF v_actual_latest > v_cutoff_time THEN
        RAISE EXCEPTION 'Student activity too recent for retention erasure. Latest activity: %, cutoff: %',
            v_actual_latest, v_cutoff_time
            USING ERRCODE = '22023';
    END IF;

    -- Exact inventory of every student-scoped row, taken before any mutation.
    SELECT COUNT(*) INTO v_count_sessions FROM public.intake_sessions WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_plans FROM public.study_plans WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_items FROM public.study_plan_items WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_logs FROM public.daily_progress_logs WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_outbox FROM public.outbox_events WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_keys FROM public.idempotency_keys WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_entitlements FROM public.entitlements WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_audit FROM public.audit_events
        WHERE student_id = p_student_id OR actor_user_id = p_student_id;
    v_count_students := 1;

    -- Bind this transaction id: the append-only guards now allow the removals below.
    UPDATE public.retention_erasure_authorizations
    SET active_in_transaction_id = txid_current()
    WHERE id = v_auth_id;

    -- Foreign-key dependency order.
    DELETE FROM public.study_plan_items WHERE student_id = p_student_id;
    DELETE FROM public.study_plans WHERE student_id = p_student_id;
    DELETE FROM public.daily_progress_logs WHERE student_id = p_student_id;
    DELETE FROM public.intake_sessions WHERE student_id = p_student_id;
    DELETE FROM public.outbox_events WHERE student_id = p_student_id;
    DELETE FROM public.idempotency_keys WHERE student_id = p_student_id;
    DELETE FROM public.entitlements WHERE student_id = p_student_id;
    DELETE FROM public.students WHERE id = p_student_id;

    -- Per-student quota counters carry the UUID inside scope_key and have no foreign
    -- key, so deleting the student alone leaves a durable pseudo-identifier behind.
    DELETE FROM public.ai_daily_usage WHERE scope_key = 'student:' || p_student_id::text;
    GET DIAGNOSTICS v_count_usage = ROW_COUNT;

    -- Keep the audit envelope (what happened, when) and drop every subject link.
    UPDATE public.audit_events
    SET student_id = NULL,
        actor_user_id = NULL,
        resource_id = NULL,
        metadata = '{}'::jsonb,
        request_id = NULL
    WHERE student_id = p_student_id OR actor_user_id = p_student_id;
    GET DIAGNOSTICS v_count_audit = ROW_COUNT;

    -- Transport deduplication markers are deliberately keyed without a student id so
    -- that a replayed update cannot re-register an erased identity. Their cached
    -- response body can still embed the subject, so scrub the payload but keep the
    -- marker itself.
    UPDATE public.idempotency_keys
    SET response_body = NULL
    WHERE student_id IS NULL
      AND response_body ->> 'student_id' = p_student_id::text;

    -- No reusable credential and no linkable authorization ledger row survives.
    DELETE FROM public.retention_erasure_authorizations
    WHERE student_id = p_student_id AND id <> v_auth_id;
    GET DIAGNOSTICS v_count_auth = ROW_COUNT;
    DELETE FROM public.retention_erasure_authorizations WHERE id = v_auth_id;
    v_count_auth := v_count_auth + 1;

    -- A reservation that passed its student check just before this transaction
    -- started is still waiting on the advisory lock. Taking it once more, after the
    -- counter cleanup, makes such a waiter drain *before* this transaction commits,
    -- so the post-lock student re-check sees the deletion and refuses instead of
    -- recreating a counter for an identity that no longer exists.
    PERFORM pg_advisory_xact_lock(110031, 5);

    v_erased_summary := jsonb_build_object(
        'students', v_count_students,
        'intake_sessions', v_count_sessions,
        'study_plans', v_count_plans,
        'study_plan_items', v_count_items,
        'daily_progress_logs', v_count_logs,
        'outbox_events', v_count_outbox,
        'idempotency_keys', v_count_keys,
        'entitlements', v_count_entitlements,
        'ai_daily_usage', v_count_usage,
        'retention_erasure_authorizations', v_count_auth,
        'audit_events_redacted', v_count_audit
    );

    INSERT INTO public.audit_events (
        actor_user_id, student_id, action, resource_type, resource_id, metadata
    ) VALUES (
        NULL, NULL, 'student.retention_erasure', 'student', 'REDACTED',
        jsonb_build_object(
            'retention_policy_days', p_retention_days,
            'erased_counts', v_erased_summary,
            'policy_version', '6.0_erasure_coverage',
            'occurred_at', NOW()
        )
    );

    RETURN v_erased_summary;
END;
$$;

REVOKE ALL ON FUNCTION public.execute_student_retention_erasure(UUID, INT, TEXT) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'kunkor_operator') THEN
        -- The operator may file an authorization and read back its id, nothing else.
        REVOKE ALL ON TABLE public.retention_erasure_authorizations FROM kunkor_operator;
        GRANT INSERT (student_id, authorized_by, authorization_token_hash,
                      inactivity_cutoff_days, expires_at), SELECT (id)
            ON public.retention_erasure_authorizations TO kunkor_operator;
    END IF;
END;
$$;
