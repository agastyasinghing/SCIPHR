-- FTR-01B2-2  forward migration  b2-additive-1
-- Purely additive: 15 nullable columns on fights, 13 on fighters, 2 indexes.
-- No legacy column, index, constraint, row or default is touched. No backfill.
-- Deliberately NOT idempotent (no IF NOT EXISTS): a conflicting pre-existing
-- column or index name must make this fail, and the whole script is one transaction.
-- The runner (scripts/b2_schema.py) executes it inside a single transaction after
-- preflight checks; do not run it by hand against any database you care about.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE public.fights
    ADD COLUMN source_fight_url        TEXT,
    ADD COLUMN r_source_fighter_url    TEXT,
    ADD COLUMN b_source_fighter_url    TEXT,
    ADD COLUMN result_category         TEXT,
    ADD COLUMN decision_type           TEXT,
    ADD COLUMN finish_round            SMALLINT,
    ADD COLUMN finish_time_seconds     INTEGER,
    ADD COLUMN duration_seconds        INTEGER,
    ADD COLUMN scheduled_rounds        SMALLINT,
    ADD COLUMN scheduled_rounds_flag   TEXT,
    ADD COLUMN division_std            TEXT,
    ADD COLUMN division_basis          TEXT,
    ADD COLUMN bout_sex_tag            CHAR(1),
    ADD COLUMN is_title_bout           BOOLEAN,
    ADD COLUMN source_provenance       TEXT;

ALTER TABLE public.fighters
    ADD COLUMN source_fighter_url      TEXT,
    ADD COLUMN sex                     CHAR(1),
    ADD COLUMN sex_basis               TEXT,
    ADD COLUMN primary_division        TEXT,
    ADD COLUMN primary_division_basis  TEXT,
    ADD COLUMN divisions_fought        JSONB,
    ADD COLUMN height_cm_src           DOUBLE PRECISION,
    ADD COLUMN reach_cm_src            DOUBLE PRECISION,
    ADD COLUMN age_src                 DOUBLE PRECISION,
    ADD COLUMN weight_lbs_src          DOUBLE PRECISION,
    ADD COLUMN career_block_basis      TEXT,
    ADD COLUMN identity_flag           TEXT,
    ADD COLUMN source_provenance       TEXT;

-- UNIQUE over a nullable column: any number of NULLs, no duplicate non-NULL URL.
CREATE UNIQUE INDEX uq_fights_source_fight_url ON public.fights (source_fight_url);
-- NON-unique on purpose: Montserrat Rendon / Montse Rendon are two rows, one source URL.
CREATE INDEX ix_fighters_source_fighter_url ON public.fighters (source_fighter_url);

COMMENT ON COLUMN public.fights.source_fight_url      IS 'B2 additive: UFCStats bout URL from the pinned source CSV';
COMMENT ON COLUMN public.fights.r_source_fighter_url  IS 'B2 additive: red-corner fighter source URL (per-bout identity)';
COMMENT ON COLUMN public.fights.b_source_fighter_url  IS 'B2 additive: blue-corner fighter source URL (per-bout identity)';
COMMENT ON COLUMN public.fights.result_category       IS 'B2 additive: DECISION|KO_TKO|SUBMISSION|TKO_DOCTOR|DQ|NO_CONTEST';
COMMENT ON COLUMN public.fights.decision_type         IS 'B2 additive: UNANIMOUS|SPLIT|MAJORITY for decisions';
COMMENT ON COLUMN public.fights.finish_round          IS 'B2 additive: finish round from source';
COMMENT ON COLUMN public.fights.finish_time_seconds   IS 'B2 additive: clock seconds within finish round (may exceed 300 in early eras)';
COMMENT ON COLUMN public.fights.duration_seconds      IS 'B2 additive: total fight duration seconds from source';
COMMENT ON COLUMN public.fights.scheduled_rounds      IS 'B2 additive: raw source num_rounds';
COMMENT ON COLUMN public.fights.scheduled_rounds_flag IS 'B2 additive: ok|unreliable (source values 0/1/2 are unreliable)';
COMMENT ON COLUMN public.fights.division_std          IS 'B2 additive: standardised division, NULL when not derivable';
COMMENT ON COLUMN public.fights.division_basis        IS 'B2 additive: provenance label for division_std';
COMMENT ON COLUMN public.fights.bout_sex_tag          IS 'B2 additive: raw source M/F bout tag (not fighter sex)';
COMMENT ON COLUMN public.fights.is_title_bout         IS 'B2 additive: source title_fight flag';
COMMENT ON COLUMN public.fights.source_provenance     IS 'B2 additive: source file provenance string';
COMMENT ON COLUMN public.fighters.source_fighter_url      IS 'B2 additive: UFCStats fighter URL (NOT unique: Rendon has two rows)';
COMMENT ON COLUMN public.fighters.sex                     IS 'B2 additive: M|F derived from source bouts';
COMMENT ON COLUMN public.fighters.sex_basis               IS 'B2 additive: evidence label for sex';
COMMENT ON COLUMN public.fighters.primary_division        IS 'B2 additive: most recent standard-division bout';
COMMENT ON COLUMN public.fighters.primary_division_basis  IS 'B2 additive: evidence label for primary_division';
COMMENT ON COLUMN public.fighters.divisions_fought        IS 'B2 additive: JSON array of standard divisions, first-seen order';
COMMENT ON COLUMN public.fighters.height_cm_src           IS 'B2 additive: source height, NULL = missing in source';
COMMENT ON COLUMN public.fighters.reach_cm_src            IS 'B2 additive: source reach, NULL = missing in source';
COMMENT ON COLUMN public.fighters.age_src                 IS 'B2 additive: source age at latest bout, NULL = missing in source';
COMMENT ON COLUMN public.fighters.weight_lbs_src          IS 'B2 additive: source weight, NULL = missing in source';
COMMENT ON COLUMN public.fighters.career_block_basis      IS 'B2 additive: source_placeholder_zero|source_values|source_nan';
COMMENT ON COLUMN public.fighters.identity_flag           IS 'B2 additive: NAME_SHARED_BY_MULTIPLE_SOURCE_URLS|SOURCE_URL_UNDER_MULTIPLE_NAMES';
COMMENT ON COLUMN public.fighters.source_provenance       IS 'B2 additive: source file provenance string';
