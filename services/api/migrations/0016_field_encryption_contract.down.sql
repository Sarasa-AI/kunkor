-- SQL has no field keys. Never recreate placeholder plaintext for real data.
-- A populated rollback requires an independently tested restore/cutover plan.
LOCK TABLE public.students, public.study_plans, public.daily_progress_logs,
    public.intake_sessions, public.outbox_events IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.students)
       OR EXISTS (SELECT 1 FROM public.study_plans)
       OR EXISTS (SELECT 1 FROM public.daily_progress_logs)
       OR EXISTS (SELECT 1 FROM public.intake_sessions)
       OR EXISTS (SELECT 1 FROM public.outbox_events)
    THEN
        RAISE EXCEPTION 'Cannot reconstruct plaintext on populated tables; restore an appropriate backup instead.';
    END IF;
END;
$$;

ALTER TABLE public.students
    ADD COLUMN first_name VARCHAR(100),
    ADD COLUMN telegram_username VARCHAR(100);
ALTER TABLE public.study_plans
    ALTER COLUMN raw_proposal_enc DROP NOT NULL,
    ALTER COLUMN intake_slots_enc DROP NOT NULL,
    ADD COLUMN raw_proposal JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN intake_slots JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE public.daily_progress_logs ADD COLUMN student_notes TEXT;
ALTER TABLE public.intake_sessions
    ALTER COLUMN slots_enc DROP NOT NULL,
    ADD COLUMN slots JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE public.outbox_events
    ALTER COLUMN payload_enc DROP NOT NULL,
    ADD COLUMN payload JSONB NOT NULL DEFAULT '{}'::jsonb;
