-- 0012_study_plan_immutability.down.sql
-- Restore the pre-0012 state: no write protection on plan history.

DROP TRIGGER IF EXISTS trg_study_plan_items_append_only ON study_plan_items;
DROP TRIGGER IF EXISTS trg_study_plans_append_only ON study_plans;
DROP FUNCTION IF EXISTS prevent_study_plan_item_rewrite();
DROP FUNCTION IF EXISTS prevent_study_plan_rewrite();
