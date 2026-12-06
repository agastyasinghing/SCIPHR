# FTR-01B2-A — Source-to-Database Reconciliation and Recovery Plan

**Ticket:** FTR-01B2-A (strict read-only audit)  **Date:** 2026-11-27
**Changed by this ticket:** this document only. No application code, schema, DB row, CSV, model, dependency, or prediction log was modified. Nothing was committed or pushed.
**Labels:** **CONFIRMED** (observed this session) · **INFERRED** · **PROPOSED** · **UNKNOWN**.

---

## 0. Headline results

| Question | Answer |
|---|---|
| Does the source still reconcile with the DB? | **Yes, at bout level (CONFIRMED).** 8,231/8,231 bouts join one-to-one on `(date, r_name, b_name)`; 0 left-only, 0 right-only, 0 reversed-corner, 0 duplicates; `winner` and `weight_class` agree on all 8,231. Fighter name sets are identical (2,615 = 2,615). |
| Are the earlier audit counts right? | **Mostly.** Every missingness, zero-block, result-vocabulary and women's-division count reproduces exactly. **Six items differ** (§3). |
| **New material finding** | **Fighter identity is not 1:1 with fighter name in the source.** *Bruno Silva* is **two different people** (two source URLs, flyweight 14-5-2 and middleweight 23-12-0) merged into **one** DB fighter row (id 7300) that shows only the flyweight's stats against 19 bouts. *Montserrat/Montse Rendon* is **one person** split across **two** DB rows. FTR-01A2 §1.1 stated "no name collisions, no duplicate identities" — **REFUTED**. The two defects cancel in the headline counts (2,615 names = 2,615 URLs = 2,615 DB rows), which is why they were missed. |
| Is the finish method recoverable? | **Yes, 100% (CONFIRMED).** Every bout has a `result`; the proposed category map covers 8,231/8,231 with 0 `UNKNOWN`. |
| Are divisions and sex recoverable? | **Yes for 2,539 of 2,615 fighters' primary division and all bouts' sex tags.** 76 fighters have no standard-division bout (all male by rule) and need a fallback. |
| Physical measurements? | Height 41, reach 671, age 158, weight 18 are NaN in the source for **every** row of those fighters (no earlier non-NaN row exists to recover from; age is NaN exactly where DOB is NaN). Restorable only as "unavailable", not as values. |
| Is the migration safe to start? | **Not until the two identity defects have a human decision (§12 H1–H2).** All other recovery is additive and deterministic. |
| Branch state | **B1 is not in `main`.** `main` is `53b7c1c`; `ftr-01b1-profile-read-model` is `f9106b0` (PR #22 open, not merged). Any B2 work depends on B1 code, so it must be stacked on the B1 branch (or wait for the merge). |

---

## 1. Branch and environment state (CONFIRMED)

- Current branch `ftr-01b1-profile-read-model`, HEAD `f9106b0289f5a04e18232a08fd51e6c876d6d3f8`; `git fetch` run (remote refs only). `origin/main` = `53b7c1c` (merge of PR #21; `a343a73` is the version-bump commit it merged). `git merge-base --is-ancestor HEAD origin/main` → **false**: B1 is not on `main`.
- Working tree: ` M backend/requirements-prod.txt` (unrelated anyio change, untouched) and an unrelated untracked folder `info340-au26a-problem-08-agastyasinghing/` (untouched). This document is new and untracked.
- DB: PostgreSQL (Supabase pooler). Tables and counts: `fighters` 2,615 · `fights` 8,231 (ids 16501–24731) · `predictions_log` 9 · `events`, `event_fights`, `odds_history`, `narrative_outcomes` 0. **No `alembic_version` table** (schema was created by `Base.metadata.create_all`).
- **Process finding (CONFIRMED):** the connection option `-c default_transaction_read_only=on` used in earlier tickets is **not honoured by this pooler** (`SHOW default_transaction_read_only` → `off`). Every statement this ticket issued was a SELECT, and later queries ran inside `SET TRANSACTION READ ONLY` (`transaction_read_only = on` verified). Earlier tickets' "read-only session" wording should be read as "SELECT-only by construction". Any future migration tooling must enforce read-only dry-runs itself.

## 2. Source files (CONFIRMED; hashes recomputed)

| File | Rows × cols | SHA-256 | Match with A2? |
|---|---|---|---|
| `UFC_full_data_golden.csv` (original) | 8,231 × 5,437 | `09d939da18ad9192cfb9fd3d061812c89f01840557284e99f6193db5f533d100` | identical |
| `golden_full_converted.csv` (converted) | 8,231 × 5,426 | `96ec2ac310378b181dfd5d9eae2b8116aeba0e3ace5d24fef050b326d0fcb80d` | identical |

Neither file was modified. The conversion drops columns including `fight_url`, `event_url`, `fight_duration_minutes`, `r1…r5_duration` and `fighter_dob` (5,437 → 5,426 columns; A2 §2 lists them). **There is no `finish` column in either header** (CONFIRMED: root cause of `fights.method` NULL, `migrate_csv.py:346`).

Lineage (CONFIRMED): original → `convert_golden_FULL.py` (`fillna(0)` at line 86) → converted → `migrate_csv.py` → Supabase. Converted-vs-original: all of `winner, weight_class, gender, result, result_details, finish_round, finish_time, num_rounds, title_fight, r_url, b_url` agree on 8,231/8,231 rows once NaN→0 is applied (0 mismatches each).

---

## 3. Verification of prior audit counts

| Prior claim (A / A2) | This audit | Verdict |
|---|---|---|
| 8,231 bouts, 2,615 fighters, date range 1994-03-11 → 2025-10-04 | same | CONFIRMED |
| `(date, r_name, b_name)` unique in CSVs and DB | 0 duplicates in all three; `fight_url` also unique (8,231) | CONFIRMED |
| **Name ⇔ URL 1:1, no name collisions, no duplicate identities (A2 §1.1)** | **2,616 distinct (name, URL) pairs**; *Bruno Silva* ↔ 2 URLs, one URL ↔ 2 names (*Montse*/*Montserrat Rendon*) | **REFUTED** |
| Height NaN 48 rows / 41 latest; reach 1,322 / 671; age 269 / 158; weight 22 / 18 | identical | CONFIRMED |
| Zero counts, all rows / latest: SlpM 340/200, Str_Acc 340/200, SApM 320/184, Str_Def 322/186, TD_Avg 1,674/661, TD_Acc 1,674/661, TD_Def 921/471, Sub_Avg 3,983/1,100 | identical | CONFIRMED |
| Knockdowns NaN 42 rows; zero 13,401 rows | NaN 42; zero 13,401; zero on latest row **2,373** (A2: 2,370) | CONFIRMED / ±3 (latest-row tie handling) |
| 181 all-seven-zero fighters; 181/181 zero on every row; all have record > 0 | 181 / 181 / 181; **DB set equals source set exactly** | CONFIRMED |
| Era: 158 last-bout 1993–2000, 1 in 2006–2010, 22 in 2024–2026 | by year: 1994:21, 1995:26, 1996:24, 1997:29, 1998:15, 1999:24, 2000:19 (=158), 2007:1, 2025:22; 121 are `fight_number = 0` | CONFIRMED |
| Partial zeros: SlpM=0∧Str_Acc=0 → 19; Str_Def=0 → 5; TD_Acc=0∧TD_Avg>0 → 0; TD_Def=0 → 290 | 19 / 5 / 0 / 290 | CONFIRMED |
| `fighter_*` constant per fighter | height, reach, weight, DOB, stance: 0 fighters vary | CONFIRMED |
| DB physicals = source with NaN→0 (weight NaN→185) | 0 mismatches on height, reach, age, weight (unique-name fighters) | CONFIRMED |
| 45 fighters with two bouts on one date | 45 fighters, 65 (fighter, date) pairs, **max 4 bouts on one date**; 1994–1999 only | CONFIRMED (max-4 is new detail) |
| `fight_number == bouts − 1` for 99.5% of fighters | **2,613 / 2,615 = 99.92%** by source URL (A2 counted by name) | **DIFFERS** (name-merge artefact) |
| Standard-division count per fighter: 1→1,760; 2→723; 3→54; 4→2; 0→76 | 1→**1,761**; 2→**722**; 3→54; 4→2; 0→76 | **DIFFERS** (Bruno Silva counted as 2 divisions by name; by URL he is two 1-division fighters) |
| lbs-derived class ≠ most-recent standard class: 186/2,539 | **187** | DIFFERS by 1 (same cause) |
| lbs-derived ≠ modal: 334; most-recent ≠ modal: 287 | 288 and 219 with a recency tie-break; 126 fighters have an **exact modal tie**, so these counts depend on the tie rule | **DIFFERS / tie-rule-dependent** (A2 did not state a tie rule) |
| Derived-stat coverage of the 181: 164 with non-zero bout minutes, 147 with strike attempts | **181** with minutes > 0 (only 1 bout in the whole file has zero duration); strike attempts > 0: **147** | **DIFFERS** (164 not reproducible; 147 confirmed) |
| Result vocabulary: 8 values, 8,231 complete; `result_details` NaN 21 (doctor 19, DQ 1, Submission 1) | identical | CONFIRMED |
| `gender`: F = 864 bouts = exactly the 864 Women's-division bouts | identical (0 F outside a Women's division, 0 M inside) | CONFIRMED |
| 14 women carry both F and M tags (their Catch Weight bouts are tagged M) | 14 women; their 16 M-tagged bouts are all `Catch Weight` | CONFIRMED |
| `predictions_log` 9 rows reference fighters by name | 9 rows; **none** name Bruno Silva or either Rendon spelling | CONFIRMED |
| Women's DB class collapsed into men's labels | DB women: Strawweight 102, Flyweight 79, Bantamweight 67, Featherweight 7 vs true Women's 98/80/69/8; 13 women carry a DB class different from their true division | CONFIRMED (counts refined) |

Nothing in A2's physical, zero-block, or result-vocabulary tables was found wrong. The discrepancies are all downstream of treating *name* as identity.

---

## 4. Identity findings (new; CONFIRMED)

### 4.1 Natural and stable keys
| Key | Evidence | Use |
|---|---|---|
| Bout natural key `(date, r_name, b_name)` | unique in source, converted CSV and DB (`uq_fight`); 8,231 ↔ 8,231 one-to-one; no corner reversal | **Safe update key for `fights`** (guard: also assert `winner` and `weight_class` equal) |
| Bout source id `fight_url` | present on all 8,231, unique; **not stored in the DB** | recommend storing (§8) |
| Fighter source id `f_N_url` | present on all rows; 2,615 distinct | the only reliable fighter identity |
| Fighter name | **not unique per person** (Bruno Silva) and **not stable per person** (Rendon) | **never** a sole key for fighter-level writes |
| DB `fighters.name` (unique index) / `fighters.id` | 2,615 rows; no duplicate names | existing PKs preserved; ids untouched |

### 4.2 Bruno Silva — two people, one DB row
| | URL `…294aa73dbf37d281` | URL `…12ebd7d157e91701` |
|---|---|---|
| Bouts | 8 (2020-03-14 → 2025-06-07) | 11 (2021-06-19 → 2025-05-10) |
| Division | Flyweight (125 lb) | Middleweight (185 lb) |
| Scraped record | 14-5-2 | 23-12-0 |
| DOB / height / reach | 1990-03-16 / 162.56 / 165.1 | 1989-07-13 / 182.88 / 187.96 |

DB: one `fighters` row (id 7300) carrying the **flyweight's** profile (14-5-2, 125 lb, last fight 2025-06-07 vs Joshua Van), and **all 19** bouts under the name. Consequences (CONFIRMED by reading code, not run): `/fighter/Bruno Silva` shows flyweight stats with 19 bouts and a W/L history mixing both men; `GoldenFeatureCalculator` / `latest_features` / `/predict` use the flyweight vector for any "Bruno Silva"; `IntelligenceOrchestrator` fetches all 19 fights for him. **This is a pre-existing data defect, not caused by B1; fixing it must not change `latest_features` (§13).**

### 4.3 Montserrat / Montse Rendon — one person, two DB rows
One URL (`…60193e707634e560`), same DOB 1989-03-16, same stats on every row, 3 bouts: 2 under "Montserrat Rendon" (2023-09-23, 2024-03-23), 1 under "Montse Rendon" (2025-09-13, the latest). DB has **two** fighter rows (id 7701 "Montserrat Rendon" last_fight 2024-03-23; id 7885 "Montse Rendon" last_fight 2025-09-13). Each shows a partial history. B1's identity resolver treats them as two fighters (correct for the data as stored).

### 4.4 Other identity screens (CONFIRMED)
- Source names containing leading/trailing/double spaces or non-printable characters: **0**; non-ASCII: **0**; case/space-normalised name collisions: **0**; token-sorted collisions: only Bruno Silva.
- 50 fighter rows share (DOB, height) with another URL. Inspected: all are different names; coincidental or relatives (e.g. Matt/Mark Hughes are twins). One pair deserves a human glance: **Joe Ellenberger vs Jake Ellenberger** (same DOB 1985-03-28 and height, records 15-2 vs 31-15, 2 vs 21 bouts) → **UNKNOWN** whether an alias; evidence says distinct people (different records/URLs). **Do not merge.**
- Self-fights 0; `winner` is a corner name for 8,230 bouts and `No Contest` for 1.

---

## 5. Audit area results

### 5.1 Finish categories and result details (CONFIRMED)
`result` (0 NaN): Decision 3,698 · KO/TKO 2,635 · Submission 1,626 · Decision - Unanimous 131 · TKO - Doctor's Stoppage 98 · DQ 23 · Decision - Split 19 · Could Not Continue 1.
`result_details` NaN 21: Doctor's Stoppage 19, DQ 1 (2017 Godbeer), Submission 1 (1995) — none affects the category.
`Decision` details: Unanimous 2,870 · Split 767 · Majority 61. `Decision - Unanimous/Split` details are **scorecard text** (100% match a `n - n` pattern), not a type label.
The single No Contest (2025-09-13 Reese vs Dumas): `result = Could Not Continue`, `winner = No Contest`, `winner_encoded = -1`.
23 DQ bouts all name a winner (`winner_encoded` 1 for 13, 0 for 10, corner-based). One DQ-labelled bout is *"Rear Naked Choke Overturned - Failed Drug Test"* (Trujillo, 2015) — a result overturned for a drug failure recorded as DQ (**INFERRED** semantic; category stays `DQ`).
Draws: **0 bouts** (`winner` is never a draw) while 436 fighters carry draws in their scraped record — draws are **not recoverable from this source** (class C).

### 5.2 Decision types, finish rounds and times (CONFIRMED)
- Decision type: UNANIMOUS 3,001 (2,870 + 131) · SPLIT 786 (767 + 19) · MAJORITY 61. Total decisions 3,848. No "Draw" text anywhere.
- `finish_round` (0 NaN): 1→2,329 · 2→1,357 · 3→4,181 · 4→49 · 5→315.
- `finish_time` (0 NaN, all `m:ss`): clock **within** `finish_round`. Seconds range 0–949. **32 bouts exceed 300 s** (all `num_rounds` 0 or 1, early no-round-limit era) — so `finish_time` is not capped at a 5-minute round. Decisions: 3,810 are `5:00`; 23 are `3:00`; others `2:00`, `8:00` (odd early formats).
- `fight_duration_minutes` (0 NaN) equals `(finish_round − 1) × 300 + finish_time` seconds on **all 8,231 bouts** (0 differences > 1 s). 1 bout has duration 0 (Varelans vs Moreira 1996-02-16, a `Decision` with `0:00`) — a source anomaly.
- `num_rounds`: 0 → 31 bouts, 1 → 167, 2 → 11, 3 → 7,290, 5 → 732. Treat 0/1/2 as "scheduled rounds not reliably recorded"; **24 decisions have `finish_round ≠ num_rounds`** (23 where `num_rounds = 1`) and **4 finishes have `finish_round > num_rounds`**.

### 5.3 Divisions (CONFIRMED)
`weight_class`: 9 men's divisions + 4 Women's = 8,041 bouts (Lightweight 1,387 · Welterweight 1,342 · Middleweight 1,089 · Featherweight 805 · Heavyweight 738 · Bantamweight 723 · Light Heavyweight 709 · Flyweight 384 · Women's Strawweight 347 · Flyweight 258 · Bantamweight 229 · Featherweight 30). Non-standard (190): Open Weight 101 · Catch Weight 72 · **NaN 10** · "UFC Light Heavyweight Title" 1 · "UFC Bantamweight Title" 1 · "UFC Middleweight Title" 1 · "UFC 2/3/4 Tournament Title" 3 · "Nieznana" (Polish "unknown") 1.
- The 10 NaN bouts are all 1995–1996 events (UFC 5–10, Ultimate Ultimate '95/'96), `num_rounds = 1`; 7 are title/tournament-final bouts. Division is **not inferable** from the file → keep NULL.
- Three "UFC <division> Title" labels (2025) name their division explicitly (205/135/185 lb fighters); `title_fight` is `False` on all three and on the three tournament labels (6 label/flag conflicts). `title_fight` itself: True 443, False 7,788.
- DB `fights.weight_class` equals the source exactly including the 10 `'0'` strings (artefact of `fillna(0)`).

### 5.4 Fighter sex (CONFIRMED / PROPOSED rule)
Rule (PROPOSED, already evaluated on all data): **F iff any bout has `gender = F` or a Women's division; else M.** Result by source URL: **F 255 · M 2,360**.
Evidence strength: `F_women_division` 255 · `M_standard_bout` 2,284 · **`M_nonstandard_only` 76 (weakest: only Open/Catch/tournament bouts, all tagged M)**.
Safety checks: 0 F-rule fighters with an M-tagged *men's standard* bout; **0 bouts with exactly one F-rule fighter** (no cross-sex bout); 14 women have both tags, all via Catch Weight (16 M-tagged bouts). Residual risk (**UNKNOWN**): a woman whose every bout is a Catch-Weight bout tagged M would be misclassified — none is visible (no cross-sex bout, and the 76 are 155–770 lb).

### 5.5 Primary division (PROPOSED; evaluated)
Candidate rule: **division of the most recent standard-division bout.** 2,539 fighters have ≥ 1 standard bout; **76 have none** (Open Weight 137 rows, 6 NaN, 2 Catch, 3 tournament labels, 1 "Nieznana"). Divisions fought per fighter: 1 → 1,761 · 2 → 722 · 3 → 54 · 4 → 2; **778 fighters moved divisions**. 0 fighters have two different standard classes on their most recent date (no recency tie).
Primary-division (most-recent) distribution: Women's Strawweight 98 · Flyweight 80 · Bantamweight 69 · Featherweight 8; men's Bantamweight 250 · Featherweight 255 · Flyweight 135 · Heavyweight 255 · Light Heavyweight 194 · Lightweight 432 · Middleweight 338 · Welterweight 425.
Disagreement with the current DB `fighters.weight_class` (derived from `weight_lbs`): **187** fighters. Most-recent vs modal disagree for **219** (recency tie-break) with **126 exact modal ties** — the recency-vs-modal choice is a human decision (H6). 27 fighters' latest bout is non-standard although they have standard history.

### 5.6 Physical measurement missingness (CONFIRMED)
Per fighter (latest row = every row, since constant): height NaN **41**, reach **671**, age **158**, weight **18**; **NaN on the latest row ⇒ NaN on all of that fighter's rows (0 recoverable from another row)**. Age is NaN **exactly** where `fighter_dob` is NaN (158 = 158) — age cannot be derived from DOB when DOB is absent; where both exist, `age` = floor((bout date − DOB)/365.25) on 97.7% of rows and is within 1.0 year on 100% (age is **age at that bout**, varies by row; stored DB `age` is age at the last bout).
Bounds: height 152.4–210.8, reach 147.3–213.4, age 18–51, weight 115–770 (770 lb = Emmanuel Yarborough, 410 lb = Thomas Ramirez — genuine heavyweights). 0 values out of the B1 sanity bounds.
DB: height/reach/age NaN are stored as **0.0** (41/671/158) and weight NaN as **185.0**. A true 185 lb weight and a defaulted one are indistinguishable in the DB: **315 fighters truly 185 lb vs 18 defaulted** (333 DB rows at 185). Only the source distinguishes them.

### 5.7 Source placeholder career-stat blocks (CONFIRMED)
181 fighters have all seven career stats exactly 0 on every row; **0 fighters have mixed rows**; **no NaN exists in any of the seven columns in the whole file** (the zero is in the source, not a conversion artefact). All 181 have `w+l+d > 0`. DB all-seven-zero set = source set (identical names). Partial patterns as in §3.
Derived-stat coverage for these 181 (from per-bout totals, not official values): minutes > 0 for all 181; sig-strike attempts > 0 for 147. Official values remain **unrecoverable** (class D); dataset-derived values are possible but must be separately labelled (A2 §3.3).

### 5.8 Ambiguous, unmatched and conflicting records (CONFIRMED)
- Unmatched: 0 source bouts without a DB row; 0 DB bouts without a source row; 0 source fighter names without a DB fighter; 0 DB fighters without a bout. (Mapping a source URL to its DB row by *latest-row name* misses "Montserrat Rendon"; alias names must be taken from all bouts.)
- Duplicates: 0 duplicate bouts; 0 duplicate DB fighter names. 184 rematch pairs (same pair, different dates) — legitimate.
- Conflicts: Bruno Silva (§4.2), Rendon (§4.3), 6 `Title` label vs `title_fight=False` conflicts, 24 decisions with round/scheduled-rounds mismatch, 4 finishes beyond `num_rounds`, 1 zero-duration bout, 10 NaN divisions, 1 `Nieznana`.
- Same-day multi-bout fighters: 45 fighters / 65 pairs (UFC tournament nights); "latest row" is ambiguous for them in `latest_features` only (model input — leave alone).

---

## 6. Source field mappings

| Target (proposed) | Source column (original) | Conversion / rule | Basis label |
|---|---|---|---|
| `fights.source_fight_url` | `fight_url` | copy | measured |
| `fights.r_source_fighter_url` / `b_source_fighter_url` | `f_1_url` / `f_2_url` | copy | measured |
| `fights.result_category` | `result` (+ `winner`) | §9 map; `Could Not Continue ∧ winner='No Contest'` → NO_CONTEST | measured |
| `fights.decision_type` | `result_details` (`Decision`) or `result` suffix | Unanimous/Split/Majority; `Decision - X` → X | measured |
| `fights.result_detail` | `result_details` | verbatim text, NaN→NULL (optional; contains scorecards/referee names) | measured |
| `fights.finish_round` | `finish_round` | int | measured |
| `fights.finish_time_seconds` | `finish_time` | `m:ss` → seconds **within round** (may exceed 300) | measured |
| `fights.duration_seconds` | `fight_duration_minutes` | `round(min × 60)`; equals `(round−1)·300 + time` on 100% | measured |
| `fights.scheduled_rounds` | `num_rounds` | raw; 0/1/2 flagged `unreliable` | measured / ambiguous |
| `fights.division_std`, `division_basis` | `weight_class` | §9 | measured / derived |
| `fights.bout_sex_tag` | `gender` | raw `M`/`F` (bout tag, **not** fighter sex) | measured |
| `fights.is_title_bout` | `title_fight` | bool (6 label conflicts noted) | measured |
| `fighters.source_fighter_url` | `f_N_url` | copy (held for Bruno Silva) | measured |
| `fighters.sex`, `sex_basis` | `gender`, `weight_class` over all bouts | §9 rule | derived |
| `fighters.primary_division`, `primary_division_basis`, `divisions_fought` | most recent standard bout | §9 | derived |
| `fighters.height_cm_src`, `reach_cm_src`, `age_src`, `weight_lbs_src` | `fighter_height_cm`, `fighter_reach_cm`, `age`, `fighter_weight_lbs` | NaN stays NULL | measured / source_nan |
| `fighters.career_block_basis` | the seven career columns | all zero ⇒ `source_placeholder_zero` | derived (validated 181/181) |

Not stored by B2 (out of scope): nickname/stance/DOB (recoverable, class B), odds, in-bout totals, dataset-derived stats (separate later phase).

---

## 7. Verified record counts (CONFIRMED)

| Entity | Original CSV | Converted CSV | DB |
|---|---|---|---|
| Bouts | 8,231 | 8,231 | 8,231 |
| Corner-rows | 16,462 | 16,462 | — |
| Distinct fighter URLs | 2,615 | 2,615 | — |
| Distinct fighter names | 2,615 | 2,615 | 2,615 (`fighters` rows) |
| Distinct (name, URL) pairs | **2,616** | — | — |
| Fighters with ≥ 1 bout | 2,615 | — | 2,615 |
| Women / Men (by URL) | 255 / 2,360 | — | not stored |
| `fights.method` non-NULL | n/a | n/a | **0** |
| `fights.weight_class` `'0'` | NaN ×10 | `'0'` ×10 | `'0'` ×10 |
| `predictions_log` | — | — | 9 |

---

## 8. Proposed additive database columns (PROPOSED — not applied)

All nullable; **no existing column is altered; `latest_features`, `fights.method`, `fights.weight_class`, `fighters.weight_class`, `weight_lbs`, `height_cm`, `reach_cm`, `age` are never written.** Existing consumers read by explicit column name or `row._mapping` (`golden_feature_calculator.py:88` uses `SELECT *` + `m.get(...)`; `intelligence/orchestrator.py:278-330` selects explicit columns), so added columns are invisible to them (**CONFIRMED by reading; tested in B2 phase 2**).

`fights` (8,231 rows): `source_fight_url` text · `r_source_fighter_url`, `b_source_fighter_url` text · `result_category` text · `decision_type` text · `result_detail` text · `finish_round` smallint · `finish_time_seconds` int · `duration_seconds` int · `scheduled_rounds` smallint · `division_std` text · `division_basis` text · `bout_sex_tag` char(1) · `is_title_bout` bool.
`fighters` (2,615 rows): `source_fighter_url` text · `sex` char(1) · `sex_basis` text · `primary_division` text · `primary_division_basis` text · `divisions_fought` json · `height_cm_src`, `reach_cm_src`, `age_src`, `weight_lbs_src` float (NULL = missing in source) · `career_block_basis` text · `identity_flag` text · `source_provenance` text (e.g. `ufcstats_scrape_golden_csv@sha256:09d939da…`).
Unique index candidates: `fights.source_fight_url` (unique), `fighters.source_fighter_url` (**non-unique** because of Rendon).

Why per-bout fighter URLs on `fights`: they let history/attribution disambiguate Bruno Silva's 19 bouts **without renaming any fighter or changing any primary key**.

---

## 9. Normalization rules (PROPOSED; evaluated on all 8,231 bouts)

**Result → `result_category` / `decision_type`**

| `result` | `result_category` | `decision_type` | Bouts |
|---|---|---|---|
| KO/TKO | KO_TKO | — | 2,635 |
| TKO - Doctor's Stoppage | TKO_DOCTOR | — | 98 |
| Submission | SUBMISSION | — | 1,626 |
| Decision (+ Unanimous/Split/Majority) | DECISION | UNANIMOUS / SPLIT / MAJORITY | 3,698 |
| Decision - Unanimous / - Split | DECISION | UNANIMOUS / SPLIT | 150 |
| DQ | DQ | — | 23 |
| Could Not Continue ∧ winner = "No Contest" | NO_CONTEST | — | 1 |
| anything else | UNKNOWN | — | **0** |

Finish = KO_TKO ∪ TKO_DOCTOR ∪ SUBMISSION = **4,359**; decisions **3,848**; DQ 23; NC 1. **Do not** write these into `fights.method` (§13): existing consumers substring-match it (`fight_dna`, `win_path`, `utils._is_finish`), so changing it changes `/predict` intelligence output.

**Division → `division_std` / `division_basis`:** the 13 standard labels → itself (`standard_label`, 8,041); the 3 "UFC <division> Title" labels → that division (`label_embedded_division`, 3; **H5**); Open/Catch Weight → NULL (`open_or_catch_weight`, 173); 3 tournament labels + "Nieznana" → NULL (`tournament_or_unrecognised_label`, 4); NaN → NULL (`source_missing`, 10). **`division_std` NULL for 187 bouts.** Women's labels keep the `Women's` prefix; sexes are never pooled.

**Sex:** F iff any bout is `gender = F` or a Women's division; otherwise M with basis `M_standard_bout` or the low-confidence `M_nonstandard_only`. Never from height, weight, name or opponents.

**Primary division:** most recent standard-division bout (ties on date impossible in this data); NULL with basis `no_standard_division_bout` otherwise. `divisions_fought` lists distinct standard divisions in first-seen order.

---

## 10. Missing-value and ambiguity policy (PROPOSED)

1. **NaN stays NULL** in every new `_src` column; the legacy 0/185 columns are never reinterpreted or rewritten.
2. Placeholder career blocks (181) are labelled `source_placeholder_zero`; no value is invented. Dataset-derived stats go to a separate, labelled store in a later phase.
3. Where the source is silent (draws, NaN divisions, `Nieznana`, `num_rounds` 0/1/2) write NULL + a basis label, never a guess.
4. **Identity ambiguity ⇒ skip, report, never merge.** A fighter row is written only if its name maps to exactly one source URL (2,614 of 2,615 DB rows). Bout rows are always safe to write (their natural key is unique) and carry per-bout fighter URLs.
5. Idempotent: re-running with the same source writes identical values; a changed source hash aborts.

---

## 11. Dry-run migration preview (computed in memory; no DB write; payload not stored in repo)

Natural-key verification before any proposed write:

| Check | Result |
|---|---|
| Source bouts matching exactly one DB bout on `(date, r_name, b_name)` | **8,231 / 8,231** |
| Unmatched source / unmatched DB | 0 / 0 |
| Ambiguous (>1 match) | 0 |
| Guard `winner` equal / guard `weight_class` equal (NaN→`'0'`) | 8,231 / 8,231 |
| DB ids unique, preserved | yes (16501–24731) |

Fights preview (8,231 rows would be updated; 0 unchanged because all new columns start NULL): categories DECISION 3,848 · KO_TKO 2,635 · SUBMISSION 1,626 · TKO_DOCTOR 98 · DQ 23 · NO_CONTEST 1 · UNKNOWN 0; decision types UNANIMOUS 3,001 · SPLIT 786 · MAJORITY 61; `division_std` set 8,044, NULL 187; `finish_time_seconds > 300` 32 bouts; fixture row `id 24698` (Reese vs Dumas) → NO_CONTEST, round 1, 51 s.

Fighters preview (2,615 DB rows):

| Group | Rows | Action |
|---|---|---|
| Single name ↔ single URL | 2,613 | write all proposed fighter columns |
| Montserrat / Montse Rendon (2 DB rows ↔ 1 URL) | 2 (inside the 2,613) | write attributes; set `identity_flag = SOURCE_URL_UNDER_MULTIPLE_NAMES` (**H2**) |
| Bruno Silva (1 DB row ↔ 2 URLs) | 1 | **HOLD**: no fighter-level write; `identity_flag = NAME_SHARED_BY_MULTIPLE_SOURCE_URLS`; bouts still get per-bout URLs (**H1**) |

Sex (by URL): F 255 · M 2,360; by DB row: F 256 (Rendon ×2) · M 2,359 (Bruno held ⇒ 2,358 writable). Basis: F_women_division 255 · M_standard_bout 2,284 · M_nonstandard_only 76. Primary division: 2,539 set (`most_recent_standard_bout`), 76 NULL; 778 moved divisions. Unavailable physicals: height 41 · reach 671 · age 158 · weight 18; placeholder career blocks 181.

Spot rows: **Aaron Pico** → sex M (`M_standard_bout`), primary Featherweight, height/reach NULL, age 28, weight 145, career block `source_placeholder_zero`. **Emmanuel Yarborough** → M (`M_nonstandard_only`), no division, weight 770, placeholder block. **Valentina Shevchenko** → F, primary Women's Flyweight, divisions [Women's Bantamweight, Women's Flyweight].

Preview payload hashes (for reproducibility of this audit; the files live only in the session scratchpad): fights `1252dca39c0f48d8…`, fighters `7faf71c7eb857060…`.

---

## 12. Exceptions requiring human decisions

| ID | Decision | Recommendation |
|---|---|---|
| **H1** | **Bruno Silva** (1 DB row, 2 people). Split into two fighter rows? That changes the fighter set, creates a new row/PK, rewrites 11 or 8 bout names, and would require regenerating that fighter's `latest_features` — **forbidden in B2**. | B2: hold the fighter-level write, store per-bout URLs, flag in API. A split belongs to a separate, explicitly approved ticket with model-owner sign-off. |
| **H2** | **Rendon** (2 rows, 1 person). Merge rows? | Do **not** merge in B2. Write shared `source_fighter_url`; optionally expose `same_person_as` later. |
| H3 | Joe vs Jake Ellenberger (same DOB/height, different record/URL). | Leave distinct; flag UNKNOWN. |
| H4 | `M_nonstandard_only` sex (76) is the weakest evidence. | Store with basis; exclude from sex-sensitive style peer groups unless approved. |
| H5 | Map the 3 "UFC <division> Title" labels to a division? | Yes, with basis `label_embedded_division`; they conflict with `title_fight=False`. |
| H6 | Primary division: most recent vs modal (219 differ; 126 exact ties). | Most recent standard bout (current competitive context). |
| H7 | 76 fighters without a standard bout; 10 NaN-division bouts; "Nieznana". | NULL + basis; no inference. |
| H8 | Whether `result_detail` (scorecards, referee names, free text) is stored. | Optional; omit from the first migration. |
| H9 | `scheduled_rounds` 0/1/2 (209 bouts) unreliable. | Store raw + `unreliable` flag; never compute round-based features from it. |
| H10 | DQ semantics (e.g. overturned result) and "Majority" decisions. | Keep `DQ`/`MAJORITY` categories; no reinterpretation. |
| H11 | Draws (436 fighters carry draws; 0 bouts) and the 131 record-lag fighters. | Not recoverable (class C/D); keep `record_scope` labelling from B1. |
| H12 | Authority to run writes against Supabase (backup first). | Requires explicit approval. |
| H13 | When to switch API/intelligence consumers to the new columns (changes `/predict` intelligence outputs). | Separate ticket with scorecard impact analysis. |

---

## 13. Prediction-isolation requirements (PROPOSED; mirror B1)

1. **Never write**: `fighters.latest_features`, `fights.method`, `fights.weight_class`, `fighters.weight_class`, `weight_lbs`, `height_cm`, `reach_cm`, `age`, any career-stat column, any score column; never touch `predictions_log`.
2. **Never modify**: `models/golden_model.pkl`, `src/golden_feature_calculator.py`, `src/predictor_golden.py`, `backend/intelligence/*`, `backend/db/models.py` columns already present, `convert_golden_FULL.py`/`migrate_csv.py` behaviour (do not rerun `migrate_csv.py`: it upserts `latest_features` and would overwrite protected columns).
3. **Why `method` is protected (CONFIRMED by grep):** `intelligence/fight_dna.py:67,76`, `win_path.py:54`, `utils.py:98` read `fights.method` through `IntelligenceOrchestrator`; populating it changes `/predict` intelligence signals (not the XGBoost probability).
4. Hash-pin tests (B1) continue to apply: model, 5,401 feature names, calculator, predictor, 17 intelligence files; plus a **before/after checksum of every protected column** (per-row hash of `latest_features` JSON and of all pre-existing columns) that must be identical after the migration.
5. All new SQL in the application is SELECT-only; migration writes live only in a dedicated, reviewed script that updates **only new columns**, by primary key, inside transactions with a rowcount assertion.

---

## 14. Test and rollback plan (PROPOSED)

**Tests (disposable SQLite + a Postgres clone):** natural-key match (exactly 8,231), guard mismatch aborts; idempotence (run twice → identical checksums); additive-only (information_schema diff shows only new columns; existing columns' per-row hashes unchanged); `latest_features` byte-identical; Bruno Silva held and Rendon flagged; categories 100% mapped and `UNKNOWN` = 0; counts equal §11; NaN → NULL never → 0; sex/division rules over fixtures incl. women's catch-weight; B1 API contract tests + full backend suite unchanged; `/predict` and `/predict/simple` outputs unchanged on a fixed fighter-pair set before vs after (this ticket did not run such a comparison).
**Dry-run first:** the migration tool must default to dry-run and print the §11 table; any non-zero unmatched/ambiguous count aborts.
**Rollback:** (1) take a full Supabase backup / `pg_dump` and record a per-table checksum before; (2) every change is `ALTER TABLE … ADD COLUMN` + `UPDATE … SET <new columns>` — rollback is `ALTER TABLE … DROP COLUMN` for exactly the added columns (listed in a migration manifest) or restore from backup; (3) because no existing column is touched, rollback cannot alter model inputs; (4) verify post-rollback checksums equal the pre-migration ones.

---

## 15. Recommended B2 implementation phases (PROPOSED)

| Phase | Content | Writes? |
|---|---|---|
| **B2-0** | Human decisions H1–H12; copy both CSVs + hashes to a backed-up location outside Git; stack work on the B1 branch (or wait for PR #22 merge). | none |
| **B2-1** | Offline reconciliation/dry-run script (this audit's checks as code, read-only transaction enforced), emitting the §11 report and aborting on any non-zero unmatched/ambiguous/guard failure. | none |
| **B2-2** | Additive schema (nullable columns only) applied first to a disposable/Postgres clone; consumer regression tests; then Supabase after backup + approval. | schema (approved) |
| **B2-3** | Backfill `fights` (8,231; natural-key + guard; includes per-bout URLs and categories). | new columns only |
| **B2-4** | Backfill `fighters` (2,614 writable rows; Bruno Silva held; Rendon flagged). | new columns only |
| **B2-5** | Read-through in the B1 profile read-model (additive fields: `sex`, `primary_division`, `method_category`, physical availability by source), still without touching legacy `stats`/`intelligence`. | none (code) |
| **B2-6** (separate) | Dataset-derived career stats store; identity remediation for Bruno Silva (needs model-owner sign-off); intelligence consumer switch (H13). | separate approvals |

B3 (style classifier) and the frontend remain out of scope.

---

## Appendix — method

Read-only throughout: pandas `read_csv` with `usecols` (originals untouched, SHA-256 recomputed), Supabase via SQLAlchemy (SELECT only; `SET TRANSACTION READ ONLY` verified for the later queries; the earlier pull used SELECT-only statements on a session whose read-only default the pooler ignored — see §1). Analysis scripts, pickles and preview CSVs live only in the session scratchpad (outside the repo). `DATABASE_URL` was read from `backend/.env` and never printed. Checks run: file hashes; header diff; key uniqueness (date/names, `fight_url`, name↔URL); converted-vs-original column equality; source-vs-DB outer joins on bouts and names; result/detail/round/time vocabularies and cross-checks (duration identity, round vs scheduled rounds); division vocabulary; sex rule and cross-sex safety check; primary-division candidates and tie analysis; per-fighter constancy and NaN/zero tables on all rows and latest rows; DOB↔age relation; DB-vs-source physical equality; placeholder-block era/coverage; same-date multi-bout detection; DOB+height alias screen; `predictions_log` name check; consumer grep for `fights.method` and `SELECT *`.
