-- FTR-01B2-2  rollback migration  b2-additive-1
-- Removes exactly the objects added by 001_b2_additive_schema.up.sql and nothing else.
-- Deliberately NOT idempotent (no IF EXISTS): rolling back an unapplied or
-- partially applied migration must fail. The runner additionally refuses to run
-- this when any B2 column holds data unless --allow-data-loss is given.
-- DROP COLUMN does not rewrite legacy rows; legacy column positions are unchanged.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DROP INDEX public.ix_fighters_source_fighter_url;
DROP INDEX public.uq_fights_source_fight_url;

ALTER TABLE public.fighters
    DROP COLUMN source_fighter_url,
    DROP COLUMN sex,
    DROP COLUMN sex_basis,
    DROP COLUMN primary_division,
    DROP COLUMN primary_division_basis,
    DROP COLUMN divisions_fought,
    DROP COLUMN height_cm_src,
    DROP COLUMN reach_cm_src,
    DROP COLUMN age_src,
    DROP COLUMN weight_lbs_src,
    DROP COLUMN career_block_basis,
    DROP COLUMN identity_flag,
    DROP COLUMN source_provenance;

ALTER TABLE public.fights
    DROP COLUMN source_fight_url,
    DROP COLUMN r_source_fighter_url,
    DROP COLUMN b_source_fighter_url,
    DROP COLUMN result_category,
    DROP COLUMN decision_type,
    DROP COLUMN finish_round,
    DROP COLUMN finish_time_seconds,
    DROP COLUMN duration_seconds,
    DROP COLUMN scheduled_rounds,
    DROP COLUMN scheduled_rounds_flag,
    DROP COLUMN division_std,
    DROP COLUMN division_basis,
    DROP COLUMN bout_sex_tag,
    DROP COLUMN is_title_bout,
    DROP COLUMN source_provenance;
