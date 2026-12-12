-- 0012_study_plan_immutability.up.sql
-- ADR-5: superseded plan versions are historical evidence and must not be rewritten.
--
-- study_plans needs a narrow exception that no other append-only table requires: the
-- active -> superseded status transition is how a new revision is published. That is a
-- single, schema-constrained UPDATE of one column. Everything else (duration, items,
-- proposal, revision number) is frozen once written, and DELETE stays prohibited except
-- inside the authorized retention-erasure transaction.

CREATE OR REPLACE FUNCTION prevent_study_plan_rewrite()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- Same contract as daily_progress_logs: only an authorized, active erasure
        -- registered for this exact transaction may remove historical rows.
        IF EXISTS (
            SELECT 1 FROM retention_erasure_authorizations
            WHERE student_id = OLD.student_id
              AND active_in_transaction_id = txid_current()
              AND consumed_at IS NULL
              AND expires_at >= NOW()
        ) THEN
            RETURN OLD;
        END IF;

        RAISE EXCEPTION 'Table % is append-only. DELETE requires active authorized retention erasure transaction.', TG_TABLE_NAME
        USING ERRCODE = '42501';
    END IF;

    -- UPDATE: permit exactly the supersede transition and nothing else.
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

    RAISE EXCEPTION 'Table % is append-only. Superseded plan versions are immutable; only active -> superseded is permitted.', TG_TABLE_NAME
    USING ERRCODE = '42501';
END;
$$;

DROP TRIGGER IF EXISTS trg_study_plans_append_only ON study_plans;
CREATE TRIGGER trg_study_plans_append_only
BEFORE UPDATE OR DELETE ON study_plans
FOR EACH ROW
EXECUTE FUNCTION prevent_study_plan_rewrite();

-- Plan items have no legitimate mutation at all: a revision writes new rows under a new
-- plan_id. Only authorized retention erasure may remove them.
--
-- prevent_append_only_mutation() only grants its erasure exemption to
-- daily_progress_logs, so study_plan_items needs an equivalent guard of its own. Without
-- it, execute_student_retention_erasure() fails on
-- 'DELETE FROM study_plan_items' and legitimate erasure becomes impossible.
CREATE OR REPLACE FUNCTION prevent_study_plan_item_rewrite()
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

        RAISE EXCEPTION 'Table % is append-only. DELETE requires active authorized retention erasure transaction.', TG_TABLE_NAME
        USING ERRCODE = '42501';
    END IF;

    RAISE EXCEPTION 'Table % is append-only. Plan items are immutable; a revision writes new rows.', TG_TABLE_NAME
    USING ERRCODE = '42501';
END;
$$;

DROP TRIGGER IF EXISTS trg_study_plan_items_append_only ON study_plan_items;
CREATE TRIGGER trg_study_plan_items_append_only
BEFORE UPDATE OR DELETE ON study_plan_items
FOR EACH ROW
EXECUTE FUNCTION prevent_study_plan_item_rewrite();
