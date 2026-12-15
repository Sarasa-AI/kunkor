-- Quiesce app writers before rollback. Legacy counters can survive this downgrade,
-- but token accounting has no legacy representation. If populated, use a forward
-- repair or a separately tested restore/cutover instead of dropping token data.
SELECT pg_catalog.pg_advisory_xact_lock(110031, 5);
LOCK TABLE public.ai_daily_usage, public.ai_token_reservations IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.ai_token_reservations)
       OR EXISTS (SELECT 1 FROM public.ai_daily_usage WHERE accounted_tokens <> 0)
    THEN
        RAISE EXCEPTION 'Cannot remove populated AI token accounting.';
    END IF;
END;
$$;

DROP TABLE public.ai_token_reservations;
ALTER TABLE public.ai_daily_usage DROP COLUMN accounted_tokens;
