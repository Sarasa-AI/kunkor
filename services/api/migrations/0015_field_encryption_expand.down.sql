-- The legacy columns are still authoritative for old code, but SQL cannot
-- prove they match populated ciphertext. Fail closed; use the tested restore
-- procedure if this downgrade is needed after backfill or dual writes.
LOCK TABLE public.students, public.study_plans, public.daily_progress_logs,
    public.intake_sessions, public.outbox_events IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.students
               WHERE first_name_enc IS NOT NULL OR telegram_username_enc IS NOT NULL)
       OR EXISTS (SELECT 1 FROM public.study_plans
                  WHERE intake_slots_enc IS NOT NULL OR raw_proposal_enc IS NOT NULL)
       OR EXISTS (SELECT 1 FROM public.daily_progress_logs WHERE student_notes_enc IS NOT NULL)
       OR EXISTS (SELECT 1 FROM public.intake_sessions WHERE slots_enc IS NOT NULL)
       OR EXISTS (SELECT 1 FROM public.outbox_events WHERE payload_enc IS NOT NULL)
    THEN
        RAISE EXCEPTION 'Cannot drop populated encrypted columns; restore an appropriate backup instead.';
    END IF;
END;
$$;

DROP TRIGGER trg_study_plans_append_only ON public.study_plans;
CREATE TRIGGER trg_study_plans_append_only
BEFORE UPDATE OR DELETE ON public.study_plans
FOR EACH ROW EXECUTE FUNCTION public.prevent_study_plan_rewrite();

DROP TRIGGER trg_daily_progress_logs_append_only ON public.daily_progress_logs;
CREATE TRIGGER trg_daily_progress_logs_append_only
BEFORE UPDATE OR DELETE ON public.daily_progress_logs
FOR EACH ROW EXECUTE FUNCTION public.prevent_append_only_mutation();

DROP FUNCTION public.prevent_protected_history_mutation();

ALTER TABLE public.students DROP COLUMN first_name_enc, DROP COLUMN telegram_username_enc;
ALTER TABLE public.study_plans DROP COLUMN intake_slots_enc, DROP COLUMN raw_proposal_enc;
ALTER TABLE public.daily_progress_logs DROP COLUMN student_notes_enc;
ALTER TABLE public.intake_sessions DROP COLUMN slots_enc;
ALTER TABLE public.outbox_events DROP COLUMN payload_enc;
