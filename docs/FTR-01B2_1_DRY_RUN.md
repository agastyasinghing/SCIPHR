# FTR-01B2-1 — Deterministic Source Reconciliation (read-only dry run)

**Ticket:** FTR-01B2-1  **Branch:** `ftr-01b2-1-dry-run` (from `ftr-01b2a-reconciliation-audit` @ `a6110fd`)
**Run date:** 2026-12-05  **Mode:** strict read-only. No database write, no schema change, no migration, no input-file change.
**Labels:** **OBSERVED** (this run) · **PROPOSED** · **DECISION** (needs a human).

Deliverables: `backend/scripts/b2_reconcile.py` (tool) · `backend/tests/test_b2_reconcile.py` (45 tests) · this document.

---

## 1. What the tool does

```
cd backend
python -m scripts.b2_reconcile --original <UFC_full_data_golden.csv> --converted <golden_full_converted.csv> --out <report.json>
```

Exit 0 = all assertions PASS · 1 = a FAIL · 2 = BLOCKED (inputs/DB unavailable; nothing is fabricated). The JSON report is written outside the repo; only summaries and 8-character URL tails are printed (no bulk source URLs, no secrets).

1. **Verifies SHA-256** of both CSVs against the B2-A values; a mismatch aborts before any processing.
2. **Reads the DB** in an explicit read-only transaction: `SET TRANSACTION READ ONLY` then `SHOW transaction_read_only`, which must be `on` or the tool refuses to read (SQLite: `PRAGMA query_only` verified). `default_transaction_read_only` connection options are not used. The transaction is always rolled back, never committed.
3. **No write path.** Every statement goes through `run_select`, which accepts one `SELECT`/`SHOW` only (tests prove `INSERT/UPDATE/DELETE/ALTER/DROP/TRUNCATE`, multi-statement and CTE-delete strings are rejected, and a static test scans the module). It selects explicit columns only: **never `latest_features`**, and `method` is read only to count non-NULLs.
4. Reconciles bouts on `(date, r_name, b_name)`, requiring exact one-to-one, with winner / weight_class guards; detects unmatched (both sides), duplicate (source and DB), reversed-corner, ambiguous and double-claimed rows.
5. Builds the **proposed** additive payloads (fights, fighters) in memory only, with stable SHA-256 payload hashes (canonical JSON, order-independent, verified identical across two real runs).
6. Emits 48 explicit PASS/WARN/FAIL assertions with expected (B2-A) vs observed values.

Source NA handling uses pandas' **default** NA tokens, as the converter and B2-A did (see §4 item 1).

---

## 2. Real-data result (OBSERVED)

**48 PASS / 0 WARN / 0 FAIL.** `transaction_read_only=on` verified on the real Supabase connection. Runtime about 10 s. Two consecutive runs produced identical payload hashes.

| Check | Result |
|---|---|
| Original SHA-256 `09d939da…` / converted `96ec2ac3…` | both match B2-A |
| DB counts | fights 8,231 · fighters 2,615 · predictions_log 9 · `fights.method` non-NULL **0** |
| Bouts matched exactly one-to-one | **8,231 / 8,231**; unmatched source 0, unmatched DB 0, ambiguous 0, reversed-corner 0, duplicate source 0, duplicate DB 0, double-claimed 0 |
| Guards | winner failures 0, weight_class failures 0 (10 source-missing ⇄ DB `'0'` accepted as the known `fillna(0)` artefact) |
| Converted vs original (13 columns × 8,231 rows) | 0 mismatches |
| Source identity | 2,615 URLs · 2,615 names · **2,616** (name, URL) pairs |
| DB legacy physicals vs source (NaN→0, weight NaN→185), 2,612 non-exception fighters | 0 mismatches; DB all-zero career set = source placeholder set (181 = 181) |

**Result category:** DECISION 3,848 · KO_TKO 2,635 · SUBMISSION 1,626 · TKO_DOCTOR 98 · DQ 23 · NO_CONTEST 1 · UNKNOWN 0.
**Decision type:** UNANIMOUS 3,001 · SPLIT 786 · MAJORITY 61 (0 unrecognised).
**Division (bouts):** `division_std` set 8,044 / NULL 187. Basis: standard_label 8,041 · label_embedded_division 3 · open_or_catch_weight 173 · tournament_or_unrecognised_label 4 · source_missing 10. `finish_time_seconds > 300`: 32. Duration identity mismatches 0. `scheduled_rounds` unreliable (0/1/2): 209.

**Fighters by source URL (2,615):** sex F 255 · M 2,360; basis F_women_division 255 · M_standard_bout 2,284 · **M_nonstandard_only 76 (weak evidence)**. Primary division set 2,539 / NULL 76 (`no_standard_division_bout`); 778 fighters fought more than one division; cross-sex bouts 0. Placeholder career blocks 181. Physical unavailable (source NaN): height 41 · reach 671 · age 158 · weight 18; 0 recoverable from another row; 0 fighters whose physicals vary across rows.

**Fighters by DB row (proposed writes):** 2,614 writable · 1 held · F 256 / M 2,358 (basis F_women_division 256 · M_nonstandard_only 76 · M_standard_bout 2,282) · primary division set 2,538 (Bruno Silva held) / NULL 76.

**Stable payload hashes (this tool's payload definition):**
fights `26d032a55efe3948a3a233c4f5d5879b10c0473b84f1836784d7ba0c8ab429fe` · fighters `1c9dfb629b6ed3c4ab3b6be85c085cf99506c831f6badd0c73fc97edbfd6061b`

**Proposed fights payload columns** (all 8,231 rows non-NULL unless noted): `source_fight_url`, `r_source_fighter_url`, `b_source_fighter_url`, `result_category`, `decision_type` (3,848), `finish_round`, `finish_time_seconds`, `duration_seconds`, `scheduled_rounds`, `scheduled_rounds_flag`, `division_std` (8,044), `division_basis`, `bout_sex_tag`, `is_title_bout`, `source_provenance`. `fights.method` is **not** proposed. `result_detail` is omitted (H8).

---

## 3. Identity exception inventory (OBSERVED; dry-run flags only)

| Case | Evidence | Proposed flag / action (nothing applied) |
|---|---|---|
| **H1 Bruno Silva** — DB row id 7300; name maps to **2** source URLs (tails `…bf37d281`, `…57e91701`) | 19 bouts under one name | `NAME_SHARED_BY_MULTIPLE_SOURCE_URLS`. **HOLD**: no fighter-level payload for the row. Each of his bouts keeps its own `r_/b_source_fighter_url`, so the two people stay separable at bout level. The row is not split or modified. |
| **H2 Montserrat / Montse Rendon** — DB ids 7701 and 7885; one URL (`…7634e560`) | 2 + 1 bouts | `SOURCE_URL_UNDER_MULTIPLE_NAMES` on both rows; attributes written to both (sex F, same division); rows not merged or renamed. |
| DB fighters with no source name match | 0 | none |
| Source names with no DB row | 0 | none |
| H3 Joe/Jake Ellenberger | not re-run (B2-A: distinct, UNKNOWN) | leave distinct |

---

## 4. Comparison with B2-A and explained discrepancies

Every B2-A count reproduced (bout match, result/decision, division, sex, primary division, physicals, placeholders, 32 long finish clocks, identity). Differences are all in definitions or in B2-A's wording:

1. **The 10 "NaN" weight classes are the literal text `NULL` in the original CSV.** pandas' default NA list treats `NULL` as missing, which is why B2-A and the converter saw NaN (then `fillna(0)` → DB `'0'`). My first run used `keep_default_na=False` and reported 3 FAILs, all about these same 10 rows. It was my tool's bug, not a data problem; fixed by using default NA tokens. **Consequence:** any future code that reads this CSV must use the same NA policy, or those rows become an "unrecognised label".
2. **B2-A §9 says "the 13 standard labels"; the data contains 12** (8 men's + 4 women's; 8,041 bouts). The count 8,041 is right; "13" and "9 men's divisions" in §5.3 were wording errors. No bout is affected.
3. **Label-vs-flag conflicts:** B2-A reports 6 `title_fight=False` conflicts (3 "UFC <division> Title" + 3 tournament labels). This tool counts the 3 embedded-division labels only (`title_label_vs_flag_conflicts = 3`); the tournament labels are not mapped to a division. Same data, narrower definition.
4. **Payload hashes are not comparable with B2-A's** (`1252dca3…`, `7faf71c7…`): B2-A did not record its payload definition, and this tool's payload adds `scheduled_rounds_flag` and `source_provenance` on fights. The hashes above are the reproducible ones going forward.
5. **Primary-division / sex counts by DB row vs by URL differ by design** (2,538 vs 2,539 set; F 256 vs 255) because Bruno Silva is held and the Rendon URL has two DB rows. B2-A §11 states the same numbers.
6. **New basis value `F_gender_tag_only`** (a fighter tagged F with no Women's-division bout) exists in the rules for completeness; **0 fighters** use it. `ambiguous_same_day_divisions` for primary division likewise has 0 rows (matches B2-A "no recency tie").
7. **Not re-verified here** (out of this tool's scope): the 14 women with both F/M tags, DOB+height alias screen, `predictions_log` name check, A2's derived-stat coverage, and the Ellenberger pair. They remain B2-A claims.

No B2-A claim was contradicted.

---

## 5. Human-decision inventory (H1–H13)

| ID | Dry-run treatment | Status |
|---|---|---|
| **H1** Bruno Silva | HOLD + per-bout URLs + flag | **Provisional policy applied in dry run; split of the DB row still requires model-owner sign-off (separate ticket).** Needed before B2-3/B2-4, not B2-1. |
| **H2** Rendon | write both rows, shared URL, flag, no merge | Provisional. |
| H3 Ellenberger | leave distinct | Deferred; no write impact. |
| H4 `M_nonstandard_only` (76) | stored with basis; flagged weak in report | Deferred to B3 (peer-group use). |
| H5 "UFC <division> Title" labels | mapped, `label_embedded_division` (3) | Provisional. |
| H6 primary division | most recent standard bout | Provisional (219 differ from modal; 126 modal ties). |
| H7 no-standard / NaN divisions | NULL + basis | Provisional. |
| H8 `result_detail` | omitted | Deferred. |
| H9 `scheduled_rounds` 0/1/2 | raw + `unreliable` flag (209) | Provisional. |
| H10 DQ / Majority | categories kept, no reinterpretation | Provisional. |
| H11 draws / record lag | not recoverable | Deferred. |
| **H12** write authority + backup | none exercised | **Blocks B2-2.** |
| **H13** consumer switch | none | Separate ticket; changes `/predict` intelligence output. |

**What blocks what:** nothing blocks B2-1 (done). **H12** blocks B2-2 (any schema change). **H1/H2 confirmation** blocks B2-3/B2-4. H13 blocks any consumer reading the new columns.

---

## 6. Proposed B2-2 migration plan (PROPOSED — not implemented)

1. **Precondition:** human approval of H1/H2/H5/H6/H7/H9/H10 as final, and H12 (write authority, backup first). PR #22 status is independent but B2 code should be stacked on B1.
2. **Backup + checksums:** `pg_dump` of the Supabase DB; record per-table row counts and a per-row hash of every existing column (including `fighters.latest_features`) in a manifest outside the repo.
3. **Rehearse on a disposable PostgreSQL clone first**: apply DDL, run the backfill, diff `information_schema` (only the new columns), re-hash existing columns (must be identical), run `/predict` and `/predict/simple` on a fixed fighter-pair set before/after (B2-A did not do this comparison), and run the full backend suite.
4. **DDL (additive, nullable only), applied by a reviewed script, not `create_all`:** the fights and fighters columns in B2-A §8, plus `fights.scheduled_rounds_flag` and `fights.source_provenance`. Unique index on `fights.source_fight_url`; **non-unique** index on `fighters.source_fighter_url` (Rendon). Add a minimal Alembic or hand-written migration so rollback (`DROP COLUMN` of exactly the listed columns) is scripted and tested.
5. **Backfill tool** (separate from this read-only one): defaults to dry-run; reuses this module's payload builders so the dry-run payload hash must equal the applied payload hash; updates **only new columns, by primary key, in transactions, with rowcount assertions**; aborts on any non-zero unmatched/ambiguous/guard failure or on a source-hash mismatch; idempotent on rerun.
6. **Order:** B2-3 `fights` (8,231 rows) → B2-4 `fighters` (2,614 rows; Bruno Silva untouched) → post-checks (checksums of protected columns equal pre-migration; `latest_features`, `method`, `weight_class`, legacy physicals, `predictions_log` unchanged).
7. **Never:** rerun `migrate_csv.py`, touch the model, calculator, predictor or `backend/intelligence/*`, or populate `fights.method`.
8. **Rollback:** drop the added columns (manifest-driven) or restore the backup; verify checksums match the pre-migration manifest.

---

## 7. Safety statement

No INSERT/UPDATE/DELETE/ALTER, no migration, no commit, and no file in `models/`, `src/`, `backend/intelligence/` or `backend/db/` was modified. The two source CSVs were opened read-only (hash unchanged by construction). The full backend suite (**768 passed**: 723 prior + 45 new) and the 25 prediction-isolation tests pass.
