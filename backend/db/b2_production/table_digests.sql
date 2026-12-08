-- Verbatim from FTR-01B2_PRODUCTION_READINESS.md @ 8283498, section 4.2. Read-only.
SELECT 'fights' AS tbl, count(*), md5(string_agg(md5(ROW(id, r_name, b_name, date, winner, method, weight_class)::text), '' ORDER BY id))
FROM public.fights;

SELECT 'fighters' AS tbl, count(*),
       md5(string_agg(md5(ROW(id, name, nickname, weight_class, style, is_active, photo_path, weight_lbs, height_cm,
           reach_cm, wins, losses, draws, age, slpm, str_acc, str_def, td_avg, td_acc, td_def, sub_avg, aura_score,
           chaos_contribution, mirage_meter, composite_score, last_computed_at, latest_features, was_red,
           last_fight_date, last_fight_opp, created_at, updated_at)::text), '' ORDER BY id))
FROM public.fighters;

SELECT 'events' AS tbl, count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.events t
UNION ALL SELECT 'event_fights', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.event_fights t
UNION ALL SELECT 'predictions_log', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.predictions_log t
UNION ALL SELECT 'odds_history', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.odds_history t
UNION ALL SELECT 'narrative_outcomes', count(*), md5(string_agg(md5(t::text), '' ORDER BY id)) FROM public.narrative_outcomes t;
