-- Expand only; old code can still write plaintext. Stop writers and workers
-- before the final backfill/verification and contract migration (0016).
ALTER TABLE public.students
    ADD COLUMN first_name_enc BYTEA,
    ADD COLUMN telegram_username_enc BYTEA;
ALTER TABLE public.intake_sessions ADD COLUMN slots_enc BYTEA;
ALTER TABLE public.study_plans
    ADD COLUMN intake_slots_enc BYTEA,
    ADD COLUMN raw_proposal_enc BYTEA;
ALTER TABLE public.daily_progress_logs ADD COLUMN student_notes_enc BYTEA;
ALTER TABLE public.outbox_events ADD COLUMN payload_enc BYTEA;

-- Keep 0014's guards for the other history tables. This invoker-rights guard
-- covers only the two protected history tables; no GUC or login-name bypass.
-- Whole-row comparisons apply in both 0015 and 0016, including future columns.
CREATE FUNCTION public.prevent_protected_history_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    cipher_columns TEXT[];
    old_row JSONB;
    new_row JSONB;
BEGIN
    IF TG_RELID = 'public.study_plans'::regclass THEN
        cipher_columns := ARRAY['intake_slots_enc', 'raw_proposal_enc'];
    ELSIF TG_RELID = 'public.daily_progress_logs'::regclass THEN
        cipher_columns := ARRAY['student_notes_enc'];
    ELSE
        RAISE EXCEPTION 'Unexpected protected history table.' USING ERRCODE = '42501';
    END IF;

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
            TG_TABLE_NAME USING ERRCODE = '42501';
    END IF;

    old_row := to_jsonb(OLD);
    new_row := to_jsonb(NEW);
    IF TG_RELID = 'public.study_plans'::regclass
       AND old_row ->> 'status' = 'active' AND new_row ->> 'status' = 'superseded'
       AND (new_row - 'status') = (old_row - 'status')
    THEN
        RETURN NEW;
    END IF;

    -- The effective role must be the actual table owner. A maintenance login
    -- provisioned to SET ROLE to the owner can use this path; runtime cannot.
    -- SQL cannot authenticate ciphertext: maintenance must compare plaintext
    -- in-process before writing any new envelope.
    IF new_row <> old_row
       AND (new_row - cipher_columns) = (old_row - cipher_columns)
       -- Never clear an envelope. NULL -> ciphertext is only a legacy backfill
       -- of a populated plaintext field, not a new value on historical data.
       AND NOT EXISTS (
           SELECT 1 FROM unnest(cipher_columns) AS c(column_name)
           WHERE (new_row -> c.column_name) IS DISTINCT FROM (old_row -> c.column_name)
             AND ((new_row -> c.column_name) = 'null'::jsonb
                  OR ((old_row -> c.column_name) = 'null'::jsonb
                      AND COALESCE(old_row -> left(c.column_name, -4), 'null'::jsonb) = 'null'::jsonb))
       )
       AND EXISTS (
           SELECT 1 FROM pg_catalog.pg_class
           WHERE oid = TG_RELID AND pg_get_userbyid(relowner) = CURRENT_USER
       )
    THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'Table % is append-only. UPDATE is prohibited except for an allowed status transition or owner ciphertext maintenance.',
        TG_TABLE_NAME USING ERRCODE = '42501';
END;
$$;

DROP TRIGGER trg_study_plans_append_only ON public.study_plans;
CREATE TRIGGER trg_study_plans_append_only
BEFORE UPDATE OR DELETE ON public.study_plans
FOR EACH ROW EXECUTE FUNCTION public.prevent_protected_history_mutation();

DROP TRIGGER trg_daily_progress_logs_append_only ON public.daily_progress_logs;
CREATE TRIGGER trg_daily_progress_logs_append_only
BEFORE UPDATE OR DELETE ON public.daily_progress_logs
FOR EACH ROW EXECUTE FUNCTION public.prevent_protected_history_mutation();
