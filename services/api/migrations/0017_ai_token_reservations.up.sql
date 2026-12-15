-- Preserve legacy attempts and USD holds; zero tokens here is not a backfill.
-- The aggregate must fit BIGINT-sized reports for up to 100,000 daily attempts.
-- PostgreSQL NUMERIC NaN sorts above finite values, so exclude it explicitly.
ALTER TABLE public.ai_daily_usage
    ADD COLUMN accounted_tokens NUMERIC(25, 0) NOT NULL DEFAULT 0
        CHECK (accounted_tokens >= 0 AND accounted_tokens <> 'NaN'::numeric);

-- Authorized erasure removes tickets via the student FK. The existing erasure
-- function deletes per-student counters separately and leaves aggregates intact.
CREATE TABLE public.ai_token_reservations (
    attempt_id UUID PRIMARY KEY,
    student_id UUID NOT NULL REFERENCES public.students(id) ON DELETE CASCADE,
    usage_day DATE NOT NULL,
    reserved_tokens BIGINT NOT NULL CHECK (reserved_tokens > 0),
    actual_tokens BIGINT CHECK (actual_tokens > 0)
);

CREATE INDEX idx_ai_token_reservations_student ON public.ai_token_reservations (student_id);

REVOKE ALL ON TABLE public.ai_token_reservations FROM PUBLIC;
