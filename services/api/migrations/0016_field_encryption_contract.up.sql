-- Run the application backfill with all writers stopped before applying this
-- migration. SQL can check coverage, but cannot decrypt/compare existing values.
LOCK TABLE public.students, public.study_plans, public.daily_progress_logs,
    public.intake_sessions, public.outbox_events IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.students WHERE
                   (first_name IS NULL) <> (first_name_enc IS NULL)
                   OR (telegram_username IS NULL) <> (telegram_username_enc IS NULL))
       OR EXISTS (SELECT 1 FROM public.study_plans WHERE
                   raw_proposal_enc IS NULL OR intake_slots_enc IS NULL)
       OR EXISTS (SELECT 1 FROM public.daily_progress_logs WHERE
                   (student_notes IS NULL) <> (student_notes_enc IS NULL))
       OR EXISTS (SELECT 1 FROM public.intake_sessions WHERE slots_enc IS NULL)
       OR EXISTS (SELECT 1 FROM public.outbox_events WHERE payload_enc IS NULL)
    THEN
        RAISE EXCEPTION 'Field encryption coverage is incomplete or inconsistent; run offline backfill before 0016.';
    END IF;
END;
$$;

-- Old WebApp replay records may contain a copy of intake slots or of the
-- delivery text. Keep the key/hash and rebuild these fields on authorized replay.
UPDATE public.idempotency_keys
SET response_body = response_body - 'plan'
WHERE student_id IS NOT NULL AND key LIKE 'intake:%'
  AND response_body ->> 'status' = 'plan_generated'
  AND response_body ->> 'plan_id' IS NOT NULL;

UPDATE public.idempotency_keys
SET response_body = (response_body - 'response_text') || '{"_render_response_text":true}'::jsonb
WHERE student_id IS NOT NULL AND key LIKE 'progress:%'
  AND response_body ->> 'status' IN ('plan_revised', 'progress_recorded')
  AND NULLIF(response_body ->> 'response_text', '') IS NOT NULL;

ALTER TABLE public.students DROP COLUMN first_name, DROP COLUMN telegram_username;
ALTER TABLE public.study_plans
    ALTER COLUMN raw_proposal_enc SET NOT NULL,
    ALTER COLUMN intake_slots_enc SET NOT NULL,
    DROP COLUMN raw_proposal,
    DROP COLUMN intake_slots;
ALTER TABLE public.daily_progress_logs DROP COLUMN student_notes;
ALTER TABLE public.intake_sessions ALTER COLUMN slots_enc SET NOT NULL, DROP COLUMN slots;
ALTER TABLE public.outbox_events ALTER COLUMN payload_enc SET NOT NULL, DROP COLUMN payload;
