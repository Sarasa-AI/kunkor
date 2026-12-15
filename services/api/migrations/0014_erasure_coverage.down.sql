-- 0014_erasure_coverage.down.sql
-- Restores the exact Stage 3 baseline behaviour documented in 0006 and 0012.
-- Data already erased by the up migration cannot be reconstructed; this only
-- restores schema shape, function bodies and grants.

CREATE OR REPLACE FUNCTION public.prevent_retention_auth_tampering()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Table % is an immutable audit log. DELETE is prohibited.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    IF TG_OP = 'INSERT' THEN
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
        IF NEW.student_id <> OLD.student_id
           OR NEW.authorized_by <> OLD.authorized_by
           OR NEW.authorization_token_hash <> OLD.authorization_token_hash
           OR NEW.inactivity_cutoff_days <> OLD.inactivity_cutoff_days
           OR NEW.created_at <> OLD.created_at
           OR NEW.expires_at <> OLD.expires_at
           OR NEW.id <> OLD.id THEN
            RAISE EXCEPTION 'Authorization parameters are immutable once created.'
                USING ERRCODE = '42501';
        END IF;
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

CREATE OR REPLACE FUNCTION public.prevent_append_only_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' AND TG_TABLE_NAME = 'daily_progress_logs' THEN
        IF EXISTS (
            SELECT 1 FROM retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    RAISE EXCEPTION 'Table % is append-only. UPDATE and DELETE operations are prohibited.',
        TG_TABLE_NAME
        USING ERRCODE = '42501';
END;
$$;

-- 0012 installed the study-plan guards; restore those bodies verbatim.
CREATE OR REPLACE FUNCTION public.prevent_study_plan_rewrite()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (
            SELECT 1 FROM retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;

    IF OLD.status = 'active'
       AND NEW.status = 'superseded'
       AND NEW.id = OLD.id
       AND NEW.student_id = OLD.student_id
       AND NEW.revision_no = OLD.revision_no
       AND NEW.stage_code = OLD.stage_code
       AND NEW.engine_version = OLD.engine_version
       AND NEW.rule_set_version = OLD.rule_set_version
       AND NEW.raw_proposal = OLD.raw_proposal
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
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (
            SELECT 1 FROM retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Table % is append-only. DELETE requires active authorized retention erasure transaction.',
            TG_TABLE_NAME
            USING ERRCODE = '42501';
    END IF;
    RAISE EXCEPTION 'Table % is append-only. Plan items are immutable; a revision writes new rows.',
        TG_TABLE_NAME
        USING ERRCODE = '42501';
END;
$$;

CREATE OR REPLACE FUNCTION public.execute_student_retention_erasure(
    p_student_id UUID,
    p_retention_days INT,
    p_raw_authorization_token TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_student_exists BOOLEAN;
    v_latest_activity TIMESTAMPTZ;
    v_latest_progress TIMESTAMPTZ;
    v_actual_latest TIMESTAMPTZ;
    v_cutoff_time TIMESTAMPTZ;
    v_auth_id UUID;
    v_auth_cutoff INT;
    v_computed_hash TEXT;
    v_count_students INT;
    v_count_sessions INT;
    v_count_plans INT;
    v_count_items INT;
    v_count_logs INT;
    v_count_outbox INT;
    v_count_keys INT;
    v_count_entitlements INT;
    v_erased_summary JSONB;
BEGIN
    IF p_student_id IS NULL THEN
        RAISE EXCEPTION 'student_id cannot be null' USING ERRCODE = '22004';
    END IF;
    IF p_retention_days < 0 THEN
        RAISE EXCEPTION 'retention_days must be non-negative' USING ERRCODE = '22023';
    END IF;
    IF p_raw_authorization_token IS NULL OR length(p_raw_authorization_token) < 32 THEN
        RAISE EXCEPTION 'Valid raw authorization token required (minimum 32 characters)'
            USING ERRCODE = '42501';
    END IF;

    v_computed_hash := encode(sha256(p_raw_authorization_token::bytea), 'hex');

    SELECT (id IS NOT NULL), COALESCE(updated_at, created_at)
    INTO v_student_exists, v_latest_activity
    FROM students
    WHERE id = p_student_id
    FOR UPDATE;

    IF NOT COALESCE(v_student_exists, FALSE) THEN
        RAISE EXCEPTION 'Student % not found for erasure.', p_student_id USING ERRCODE = 'P0002';
    END IF;

    SELECT id, inactivity_cutoff_days
    INTO v_auth_id, v_auth_cutoff
    FROM retention_erasure_authorizations
    WHERE student_id = p_student_id
      AND authorization_token_hash = v_computed_hash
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
    FROM daily_progress_logs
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

    SELECT COUNT(*) INTO v_count_sessions FROM intake_sessions WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_plans FROM study_plans WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_items FROM study_plan_items spi JOIN study_plans sp ON spi.plan_id = sp.id WHERE sp.student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_logs FROM daily_progress_logs WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_outbox FROM outbox_events WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_keys FROM idempotency_keys WHERE student_id = p_student_id;
    SELECT COUNT(*) INTO v_count_entitlements FROM entitlements WHERE student_id = p_student_id;
    v_count_students := 1;

    v_erased_summary := jsonb_build_object(
        'students', v_count_students,
        'intake_sessions', v_count_sessions,
        'study_plans', v_count_plans,
        'study_plan_items', v_count_items,
        'daily_progress_logs', v_count_logs,
        'outbox_events', v_count_outbox,
        'idempotency_keys', v_count_keys,
        'entitlements', v_count_entitlements
    );

    UPDATE retention_erasure_authorizations
    SET active_in_transaction_id = txid_current()
    WHERE id = v_auth_id;

    DELETE FROM study_plan_items WHERE plan_id IN (SELECT id FROM study_plans WHERE student_id = p_student_id);
    DELETE FROM study_plans WHERE student_id = p_student_id;
    DELETE FROM daily_progress_logs WHERE student_id = p_student_id;
    DELETE FROM intake_sessions WHERE student_id = p_student_id;
    DELETE FROM outbox_events WHERE student_id = p_student_id;
    DELETE FROM idempotency_keys WHERE student_id = p_student_id;
    DELETE FROM entitlements WHERE student_id = p_student_id;
    DELETE FROM students WHERE id = p_student_id;

    UPDATE retention_erasure_authorizations
    SET consumed_at = NOW(),
        active_in_transaction_id = NULL
    WHERE id = v_auth_id;

    INSERT INTO audit_events (
        actor_user_id, student_id, action, resource_type, resource_id, metadata
    ) VALUES (
        NULL, NULL, 'student.retention_erasure', 'student', 'REDACTED',
        jsonb_build_object(
            'retention_policy_days', p_retention_days,
            'erased_counts', v_erased_summary,
            'policy_version', '5.0_preimage_sha256',
            'authorization_id', v_auth_id,
            'occurred_at', NOW()
        )
    );

    RETURN v_erased_summary;
END;
$$;

DROP FUNCTION public.retention_digest_matches(BYTEA, BYTEA);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'kunkor_operator') THEN
        REVOKE INSERT (student_id, authorized_by, authorization_token_hash,
                       inactivity_cutoff_days, expires_at), SELECT (id)
            ON public.retention_erasure_authorizations FROM kunkor_operator;
        GRANT ALL ON TABLE public.retention_erasure_authorizations TO kunkor_operator;
    END IF;
END;
$$;
