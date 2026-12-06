"""
Tests for scripts/b2_reconcile.py (FTR-01B2-1, read-only reconciliation).

All fixtures are synthetic and disposable; no real source file or production
database is touched.  SQLite is used for the DB path with `PRAGMA query_only`.
"""
import hashlib
import os
import re
import sys
from datetime import date

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.models import Base  # noqa: E402
from scripts import b2_reconcile as b2  # noqa: E402

NAN = float("nan")


def U(key):
    """Realistic, synthetic, source-shaped fighter URL (16 lowercase hex id)."""
    return "http://ufcstats.com/fighter-details/" + hashlib.sha256(key.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Synthetic source builder                                                    #
# --------------------------------------------------------------------------- #

def bout(d, r, b, *, winner=None, wc="Lightweight", gender="M", result="KO/TKO",
         details="Punches", fr=1, ft="2:00", rounds=3, title=False,
         r_url=None, b_url=None, fight_url=None, dur=None, r_phys=None, b_phys=None):
    r_phys, b_phys = r_phys or {}, b_phys or {}
    row = {
        "event_date": d, "f_1_name": r, "f_2_name": b,
        "f_1_url": r_url or U(r), "f_2_url": b_url or U(b),
        "winner": winner if winner is not None else r, "weight_class": wc,
        "gender": gender, "result": result, "result_details": details,
        "finish_round": fr, "finish_time": ft, "num_rounds": rounds,
        "title_fight": title, "fight_url": fight_url or f"http://x/f/{d}/{r}/{b}",
        "fight_duration_minutes": dur if dur is not None else ((fr - 1) * 300 + b2.parse_clock(ft)) / 60,
    }
    for n, ph in ((1, r_phys), (2, b_phys)):
        row.update({
            f"f_{n}_fighter_height_cm": ph.get("h", 180.0),
            f"f_{n}_fighter_weight_lbs": ph.get("w", 155.0),
            f"f_{n}_fighter_reach_cm": ph.get("reach", 185.0),
            f"f_{n}_fighter_dob": ph.get("dob", "1990-01-01"),
            f"f_{n}_age": ph.get("age", 30.0),
        })
        for c in b2.CAREER_COLS:
            row[f"f_{n}_fighter_{c}"] = ph.get(c, 1.5)
    return row


def src_df(rows):
    df = pd.DataFrame(rows)
    df["_row"] = range(len(df))
    return b2.prepare_source(df)


def db_fights(src, override=None):
    out = []
    for i, r in src.iterrows():
        out.append({"id": i + 1, "r_name": r["f_1_name"], "b_name": r["f_2_name"],
                    "date": r["date"],
                    "winner": r["winner"] if not b2.isnull(r["winner"]) else "0",
                    "weight_class": r["weight_class"] if not b2.isnull(r["weight_class"]) else "0",
                    "method": None})
    for k, v in (override or {}).items():
        out[k[0]][k[1]] = v
    return out


def clean_rows():
    return [
        bout("2020-01-01", "A", "B", result="KO/TKO"),
        bout("2020-02-01", "C", "D", result="Decision", details="Unanimous", ft="5:00", fr=3),
        bout("2020-03-01", "E", "F", result="Submission", details="Armbar"),
    ]


# --------------------------------------------------------------------------- #
# Bout reconciliation                                                         #
# --------------------------------------------------------------------------- #

def test_clean_one_to_one():
    s = src_df(clean_rows())
    rep = b2.reconcile_bouts(s, db_fights(s))
    assert rep["exact_one_to_one"] and rep["matched"] == 3
    assert rep["unmatched_source"] == rep["unmatched_db"] == rep["ambiguous"] == 0


def test_duplicate_source_bout_is_not_one_to_one():
    rows = clean_rows() + [clean_rows()[0]]
    s = src_df(rows)
    rep = b2.reconcile_bouts(s, db_fights(s.iloc[:3]))
    assert not rep["exact_one_to_one"]
    assert rep["duplicate_source_keys"] == 1 and rep["db_rows_claimed_twice"] == 1


def test_duplicate_db_bout_is_ambiguous():
    s = src_df(clean_rows())
    f = db_fights(s)
    f.append(dict(f[0], id=99))
    rep = b2.reconcile_bouts(s, f)
    assert rep["ambiguous"] == 1 and rep["duplicate_db_keys"] == 1
    assert not rep["exact_one_to_one"]


def test_unmatched_on_both_sides():
    s = src_df(clean_rows())
    f = db_fights(s)
    f[0]["r_name"] = "Z"                      # source bout now has no DB row
    rep = b2.reconcile_bouts(s, f)
    assert rep["unmatched_source"] == 1 and rep["unmatched_db"] == 1
    assert rep["samples"]["unmatched_source"][0]["r"] == "A"


def test_reversed_corner_detected_not_matched():
    s = src_df(clean_rows())
    f = db_fights(s)
    f[0]["r_name"], f[0]["b_name"] = f[0]["b_name"], f[0]["r_name"]
    rep = b2.reconcile_bouts(s, f)
    assert rep["reversed_corner"] == 1 and rep["matched"] == 2
    assert not rep["exact_one_to_one"]


def test_winner_and_weight_class_guards():
    s = src_df(clean_rows())
    f = db_fights(s, {(0, "winner"): "Someone Else", (1, "weight_class"): "Heavyweight"})
    rep = b2.reconcile_bouts(s, f)
    assert rep["winner_guard_failures"] == 1 and rep["weight_class_guard_failures"] == 1


def test_missing_weight_class_matches_db_zero_string():
    rows = clean_rows()
    rows[0]["weight_class"] = NAN
    s = src_df(rows)
    rep = b2.reconcile_bouts(s, db_fights(s))          # DB holds '0' (fillna(0) artefact)
    assert rep["weight_class_guard_failures"] == 0
    rows[0]["weight_class"] = "NULL"                   # literal 'NULL' is NaN in default parsing
    assert b2.classify_division(float("nan")) == (None, "source_missing")


# --------------------------------------------------------------------------- #
# Result / decision / division rules                                          #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("result,winner,cat", [
    ("KO/TKO", "A", "KO_TKO"),
    ("TKO - Doctor's Stoppage", "A", "TKO_DOCTOR"),
    ("Submission", "A", "SUBMISSION"),
    ("DQ", "A", "DQ"),
    ("Decision", "A", "DECISION"),
    ("Decision - Unanimous", "A", "DECISION"),
    ("Decision - Split", "A", "DECISION"),
    ("Could Not Continue", "No Contest", "NO_CONTEST"),
    ("Could Not Continue", "A", "UNKNOWN"),          # never silently guessed
    ("Overturned", "A", "UNKNOWN"),
    (NAN, "A", "UNKNOWN"),
])
def test_result_category(result, winner, cat):
    assert b2.classify_result(result, winner) == cat


def test_majority_decision_preserved():
    assert b2.decision_type("Decision", "Majority") == "MAJORITY"
    assert b2.decision_type("Decision", "Unanimous") == "UNANIMOUS"
    assert b2.decision_type("Decision", "Split") == "SPLIT"
    assert b2.decision_type("Decision - Unanimous", "48 - 47") == "UNANIMOUS"
    assert b2.decision_type("Decision - Split", "29 - 28") == "SPLIT"
    assert b2.decision_type("Decision", "weird") is None      # reported, not guessed
    assert b2.decision_type("KO/TKO", "Punches") is None


def test_payload_covers_nc_doctor_dq_majority():
    rows = [
        bout("2021-01-01", "A", "B", result="TKO - Doctor's Stoppage", details="Doctor's Stoppage"),
        bout("2021-02-01", "C", "D", result="DQ", details=NAN),
        bout("2021-03-01", "E", "F", result="Decision", details="Majority", ft="5:00", fr=3),
        bout("2021-04-01", "G", "H", result="Could Not Continue", winner="No Contest"),
    ]
    s = src_df(rows)
    payload, summ = b2.build_fight_payload(s, {i: i + 1 for i in range(4)}, "prov")
    assert [payload[i]["result_category"] for i in (1, 2, 3, 4)] == [
        "TKO_DOCTOR", "DQ", "DECISION", "NO_CONTEST"]
    assert payload[3]["decision_type"] == "MAJORITY"
    assert payload[4]["finish_round"] == 1 and payload[4]["finish_time_seconds"] == 120
    assert summ["result_category"].get("UNKNOWN", 0) == 0
    assert "method" not in payload[1]                         # fights.method never proposed


def test_division_classification_and_missing():
    assert b2.classify_division("Lightweight") == ("Lightweight", "standard_label")
    assert b2.classify_division("Women's Strawweight") == ("Women's Strawweight", "standard_label")
    assert b2.classify_division("UFC Bantamweight Title") == ("Bantamweight", "label_embedded_division")
    assert b2.classify_division("Catch Weight") == (None, "open_or_catch_weight")
    assert b2.classify_division("UFC 2 Tournament Title") == (None, "tournament_or_unrecognised_label")
    assert b2.classify_division("Nieznana") == (None, "tournament_or_unrecognised_label")
    assert b2.classify_division(NAN) == (None, "source_missing")
    assert b2.classify_division("Strange") == (None, "unrecognised_label")


def test_finish_time_over_300s_and_clock_parse():
    assert b2.parse_clock("8:00") == 480 and b2.parse_clock("bad") is None
    s = src_df([bout("1994-03-11", "A", "B", result="Decision", details="Unanimous",
                     ft="8:00", fr=1, rounds=1)])
    _, summ = b2.build_fight_payload(s, {0: 1}, "p")
    assert summ["finish_time_over_300s"] == 1 and summ["scheduled_rounds_unreliable"] == 1


# --------------------------------------------------------------------------- #
# Fighter-level: sex, divisions, identity, missingness                        #
# --------------------------------------------------------------------------- #

def fighters_of(rows):
    s = src_df(rows)
    cf = b2.corner_frame(s)
    return s, cf, b2.derive_fighters(cf), b2.identity_inventory(cf)


def test_womens_catch_weight_does_not_flip_sex_or_division():
    rows = [
        bout("2022-01-01", "Wendy", "Vera", wc="Women's Flyweight", gender="F",
             r_url=U("wendy"), b_url=U("vera")),
        bout("2022-06-01", "Wendy", "Vera", wc="Catch Weight", gender="M",   # tagged M in source
             r_url=U("wendy"), b_url=U("vera"), fight_url="f2"),
    ]
    s, cf, fighters, _ = fighters_of(rows)
    w = fighters[U("wendy")]
    assert w["sex"] == "F" and w["sex_basis"] == "F_women_division"
    assert w["primary_division"] == "Women's Flyweight"          # catch bout is later but not standard
    assert w["divisions_fought"] == ["Women's Flyweight"]
    payload, _ = b2.build_fight_payload(s, {0: 1, 1: 2}, "p")
    assert payload[2]["division_std"] is None and payload[2]["bout_sex_tag"] == "M"   # raw tag preserved
    assert b2.cross_sex_check(s, fighters)["cross_sex_bouts"] == 0


def test_weak_sex_evidence_is_labelled():
    rows = [bout("2000-01-01", "Big", "Bigger", wc="Open Weight", r_url=U("big"), b_url=U("bigger"))]
    _, _, fighters, _ = fighters_of(rows)
    assert fighters[U("big")]["sex"] == "M" and fighters[U("big")]["sex_basis"] == "M_nonstandard_only"
    assert fighters[U("big")]["primary_division"] is None
    assert fighters[U("big")]["primary_division_basis"] == "no_standard_division_bout"


def test_primary_division_is_most_recent_standard_bout():
    rows = [
        bout("2019-01-01", "Mover", "X", wc="Welterweight", r_url=U("m"), b_url=U("x")),
        bout("2020-01-01", "Mover", "Y", wc="Middleweight", r_url=U("m"), b_url=U("y")),
        bout("2021-01-01", "Mover", "Z", wc="Catch Weight", r_url=U("m"), b_url=U("z")),
    ]
    _, _, fighters, _ = fighters_of(rows)
    assert fighters[U("m")]["primary_division"] == "Middleweight"
    assert fighters[U("m")]["divisions_fought"] == ["Welterweight", "Middleweight"]


def test_missing_division_bout_has_null_division_and_basis():
    s = src_df([bout("1995-01-01", "A", "B", wc=NAN)])
    payload, summ = b2.build_fight_payload(s, {0: 1}, "p")
    assert payload[1]["division_std"] is None and payload[1]["division_basis"] == "source_missing"
    assert summ["division_std_null"] == 1


def test_missing_physicals_stay_null_not_zero():
    rows = [bout("2020-01-01", "A", "B", r_url=U("a"), b_url=U("b"),
                 r_phys={"h": NAN, "reach": NAN, "age": NAN, "w": NAN, "dob": NAN})]
    _, _, fighters, _ = fighters_of(rows)
    a = fighters[U("a")]
    assert a["height_cm_src"] is None and a["reach_cm_src"] is None
    assert a["age_src"] is None and a["weight_lbs_src"] is None      # never 0 / 185
    assert fighters[U("b")]["height_cm_src"] == 180.0


def test_placeholder_career_block_is_labelled_not_invented():
    zeros = {c: 0.0 for c in b2.CAREER_COLS}
    _, _, fighters, _ = fighters_of([bout("2020-01-01", "A", "B", r_url=U("a"), b_url=U("b"), r_phys=zeros)])
    assert fighters[U("a")]["career_block_basis"] == "source_placeholder_zero"
    assert fighters[U("b")]["career_block_basis"] == "source_values"


def identity_rows():
    return [
        # Bruno Silva: one name, two different source URLs (two people)
        bout("2020-01-01", "Bruno Silva", "Opp1", r_url=U("bruno-fly"), b_url=U("o1"), wc="Flyweight"),
        bout("2021-01-01", "Bruno Silva", "Opp2", r_url=U("bruno-mw"), b_url=U("o2"), wc="Middleweight"),
        # Rendon: one URL, two spellings
        bout("2023-01-01", "Montserrat Rendon", "Opp3", r_url=U("rendon"), b_url=U("o3"),
             wc="Women's Bantamweight", gender="F"),
        bout("2025-01-01", "Montse Rendon", "Opp4", r_url=U("rendon"), b_url=U("o4"),
             wc="Women's Bantamweight", gender="F"),
    ]


def db_fighter_rows(names):
    return [{"id": 100 + i, "name": n, "weight_lbs": 155.0, "height_cm": 180.0, "reach_cm": 185.0,
             "age": 30.0, "wins": 1, "losses": 0, "draws": 0, "slpm": 1.5, "str_acc": 1.5,
             "str_def": 1.5, "td_avg": 1.5, "td_acc": 1.5, "td_def": 1.5, "sub_avg": 1.5}
            for i, n in enumerate(names)]


def test_bruno_silva_held_and_rendon_flagged():
    s, cf, fighters, ident = fighters_of(identity_rows())
    assert list(ident["names_with_multiple_urls"]) == ["Bruno Silva"]
    assert list(ident["urls_with_multiple_names"]) == [U("rendon")]
    assert ident["name_url_pairs"] == ident["distinct_urls"] + 1
    names = ["Bruno Silva", "Montserrat Rendon", "Montse Rendon", "Opp1", "Opp2", "Opp3", "Opp4"]
    payload, summ = b2.build_fighter_payload(db_fighter_rows(names), fighters, ident, "p")
    assert summ["held_rows"] == 1 and summ["held"][0]["name"] == "Bruno Silva"
    assert 100 not in payload                                  # held: nothing proposed for the row
    assert summ["shared_url_flagged_rows"] == 2                # both Rendon rows preserved
    rend = [p for p in payload.values() if p["source_fighter_url"] == U("rendon")]
    assert len(rend) == 2 and all(p["identity_flag"] == "SOURCE_URL_UNDER_MULTIPLE_NAMES" for p in rend)
    assert all(p["sex"] == "F" for p in rend)
    # both Bruno URLs are preserved on the bouts, never merged
    fp, _ = b2.build_fight_payload(s, {0: 1, 1: 2, 2: 3, 3: 4}, "p")
    assert {fp[1]["r_source_fighter_url"], fp[2]["r_source_fighter_url"]} == {U("bruno-fly"), U("bruno-mw")}


def test_db_fighter_without_source_is_reported_not_written():
    _, _, fighters, ident = fighters_of(identity_rows())
    payload, summ = b2.build_fighter_payload(db_fighter_rows(["Ghost"]), fighters, ident, "p")
    assert payload == {} and summ["db_fighters_without_source_name_match"] == 1


def test_payload_hash_is_stable_and_order_independent():
    a = {1: {"x": 1, "y": [1, 2]}, 2: {"x": None}}
    b = {2: {"x": None}, 1: {"y": [1, 2], "x": 1}}
    assert b2.stable_hash(a) == b2.stable_hash(b)
    assert b2.stable_hash(a) != b2.stable_hash({1: {"x": 2, "y": [1, 2]}, 2: {"x": None}})


# --------------------------------------------------------------------------- #
# Hashes, read-only enforcement, end-to-end                                   #
# --------------------------------------------------------------------------- #

def write_csvs(tmp_path, rows):
    s = src_df(rows)
    orig = tmp_path / "orig.csv"
    s.drop(columns=["_row", "date"]).to_csv(orig, index=False)
    conv = pd.DataFrame({
        "date": s["event_date"], "winner": s["winner"], "r_name": s["f_1_name"], "r_url": s["f_1_url"],
        "b_name": s["f_2_name"], "b_url": s["f_2_url"], "num_rounds": s["num_rounds"],
        "title_fight": s["title_fight"], "weight_class": s["weight_class"], "gender": s["gender"],
        "result": s["result"], "result_details": s["result_details"],
        "finish_round": s["finish_round"], "finish_time": s["finish_time"],
    }).fillna(0)
    c = tmp_path / "conv.csv"
    conv.to_csv(c, index=False)
    return str(orig), str(c), s


@pytest.fixture()
def sqlite_conn():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with engine.connect() as conn:
        yield conn


def seed(conn, s, names):
    for f in db_fights(s):
        conn.execute(text("INSERT INTO fights (id,r_name,b_name,date,winner,weight_class) "
                          "VALUES (:id,:r_name,:b_name,:date,:winner,:weight_class)"),
                     {k: (str(v) if k == "date" else v) for k, v in f.items() if k != "method"})
    for f in db_fighter_rows(names):
        conn.execute(text("INSERT INTO fighters (id,name,weight_lbs,height_cm,reach_cm,age,wins,losses,draws,"
                          "slpm,str_acc,str_def,td_avg,td_acc,td_def,sub_avg) VALUES "
                          "(:id,:name,:weight_lbs,:height_cm,:reach_cm,:age,:wins,:losses,:draws,"
                          ":slpm,:str_acc,:str_def,:td_avg,:td_acc,:td_def,:sub_avg)"), f)
    conn.commit()


def table_fingerprint(conn):
    return {t: conn.exec_driver_sql(f"SELECT COUNT(*) FROM {t}").scalar()
            for t in ("fights", "fighters", "predictions_log")}


def test_source_hash_mismatch_aborts(tmp_path, sqlite_conn):
    orig, conv, s = write_csvs(tmp_path, clean_rows())
    with pytest.raises(b2.ReconcileError, match="hash mismatch"):
        b2.run(orig, conv, sqlite_conn)                 # default expected hashes are the real ones
    h = b2.verify_hashes(orig, conv, {"original": "0" * 64, "converted": "0" * 64})
    assert not h["all_match"]


def test_end_to_end_clean_run_is_pass_and_deterministic(tmp_path, sqlite_conn):
    orig, conv, s = write_csvs(tmp_path, clean_rows())
    seed(sqlite_conn, s, ["A", "B", "C", "D", "E", "F"])
    before = table_fingerprint(sqlite_conn)
    hashes = {"original": b2.sha256_file(orig), "converted": b2.sha256_file(conv)}
    r1 = b2.run(orig, conv, sqlite_conn, expected_hashes=hashes)
    r2 = b2.run(orig, conv, sqlite_conn, expected_hashes=hashes)
    assert r1["assertion_totals"]["fail"] == 0, [a for a in r1["assertions"] if a["status"] != "PASS"]
    assert r1["payload_hashes"] == r2["payload_hashes"]
    assert r1["bout_reconciliation"]["matched"] == 3
    assert r1["read_only_mode"] == "sqlite query_only=1"
    assert table_fingerprint(sqlite_conn) == before     # nothing written


def test_end_to_end_reports_failures(tmp_path, sqlite_conn):
    orig, conv, s = write_csvs(tmp_path, clean_rows())
    seed(sqlite_conn, s, ["A", "B", "C", "D", "E", "F"])
    sqlite_conn.exec_driver_sql("PRAGMA query_only = OFF")
    sqlite_conn.exec_driver_sql("UPDATE fights SET winner='Nobody' WHERE id=1")   # fixture tampering
    sqlite_conn.commit()
    hashes = {"original": b2.sha256_file(orig), "converted": b2.sha256_file(conv)}
    rep = b2.run(orig, conv, sqlite_conn, expected_hashes=hashes)
    assert rep["assertion_totals"]["fail"] >= 1
    assert any(a["status"] == "FAIL" and "winner" in a["name"] for a in rep["assertions"])


def test_read_only_transaction_blocks_writes_on_fixture(sqlite_conn):
    b2.begin_read_only(sqlite_conn)
    with pytest.raises(Exception):
        sqlite_conn.exec_driver_sql("INSERT INTO fights (r_name,b_name,date) VALUES ('a','b','2020-01-01')")
    sqlite_conn.rollback()


@pytest.mark.parametrize("sql", [
    "INSERT INTO fights VALUES (1)", "UPDATE fights SET winner='x'", "DELETE FROM fights",
    "ALTER TABLE fights ADD COLUMN z int", "DROP TABLE fights", "TRUNCATE fights",
    "SELECT 1; DELETE FROM fights", "WITH x AS (SELECT 1) DELETE FROM fights",
])
def test_run_select_rejects_everything_but_a_single_select(sqlite_conn, sql):
    with pytest.raises(b2.ReadOnlyError):
        b2.run_select(sqlite_conn, sql)


def test_unsupported_dialect_refuses_to_read():
    class Dialect:
        name = "mysql"
    class Conn:
        dialect = Dialect()
    with pytest.raises(b2.ReadOnlyError):
        b2.begin_read_only(Conn())


def test_module_contains_no_write_path():
    src = open(b2.__file__, encoding="utf-8").read()
    assert ".commit(" not in src and "sessionmaker" not in src and "Session(" not in src
    # every SQL string literal executed by the tool is a SELECT/SHOW/read-only pragma
    sql_literals = re.findall(r'(?:exec_driver_sql|run_select)\(\s*(?:conn,\s*)?"([^"]+)"', src)
    for s in sql_literals:
        assert re.match(r"^(SELECT|SHOW|SET TRANSACTION READ ONLY|PRAGMA query_only)", s, re.I), s
    assert not re.search(r'"\s*(INSERT|UPDATE|DELETE|ALTER|DROP|TRUNCATE|CREATE)\b', src, re.I)
    assert "method" not in b2.FIGHTER_SQL.split("FROM")[0]
    assert "latest_features" not in b2.FIGHT_SQL + b2.FIGHTER_SQL


# =========================================================================== #
# R1 — completeness corrections (converted keys, per-corner URLs, clocks)     #
# =========================================================================== #
import json  # noqa: E402


def three_rows():
    return [
        bout("2020-01-01", "A", "B", r_url=U("a"), b_url=U("b")),
        bout("2020-02-01", "C", "D", r_url=U("c"), b_url=U("d"), result="Decision", details="Unanimous", ft="5:00", fr=3),
        bout("2020-03-01", "E", "F", r_url=U("e"), b_url=U("f"), result="Submission", details="Armbar"),
    ]


def cli(tmp_path, rows, *, edit_orig=None, edit_conv=None, seed_rows=None, hashes=None):
    """Run the real CLI entry point on temp CSVs + a disposable SQLite DB."""
    orig, conv, s = write_csvs(tmp_path, rows)
    if edit_orig:
        d = pd.read_csv(orig); edit_orig(d); d.to_csv(orig, index=False)
    if edit_conv:
        d = pd.read_csv(conv); res = edit_conv(d); d = d if res is None else res; d.to_csv(conv, index=False)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    base = src_df(seed_rows if seed_rows is not None else rows)
    with engine.connect() as c:
        names = sorted({n for r in seed_rows or rows for n in (r["f_1_name"], r["f_2_name"])})
        seed(c, base, names)
    h = hashes or {"original": b2.sha256_file(orig), "converted": b2.sha256_file(conv)}
    out = tmp_path / "rep.json"
    code = b2.main(["--original", orig, "--converted", conv, "--out", str(out)],
                   engine=engine, expected_hashes=h)
    rep = json.loads(out.read_text()) if out.exists() else None
    return code, rep


def failed(rep):
    return {a["name"] for a in rep["assertions"] if a["status"] == "FAIL"}


def test_cli_clean_run_exit_0(tmp_path):
    code, rep = cli(tmp_path, three_rows())
    assert code == 0 and rep["migration_ready"] and rep["payload_hashes"]
    assert rep["converted_vs_original"]["complete_key_coverage"]
    assert rep["converted_vs_original"]["exact_matched_keys"] == 3


def test_cli_clean_reordered_converted_still_passes(tmp_path):
    code, rep = cli(tmp_path, three_rows(), edit_conv=lambda d: d.iloc[::-1].reset_index(drop=True))
    assert code == 0 and rep["converted_vs_original"]["total_mismatches"] == 0


def test_cli_codex_regression_duplicate_replaces_bout(tmp_path):
    """Right row count, one bout replaced by a duplicate of another: must NOT pass."""
    def dup(d):
        d.iloc[2] = d.iloc[0]
    code, rep = cli(tmp_path, three_rows(), edit_conv=dup)
    c = rep["converted_vs_original"]
    assert code == 1
    assert c["row_counts_equal"] and c["rows_converted"] == 3
    assert c["converted_duplicate_keys"] == 1 and c["original_only_keys"] == 1
    assert c["exact_matched_keys"] == 1 and not c["complete_key_coverage"]   # dup key not matched once
    assert c["value_comparison"] == "SKIPPED_INCOMPLETE_KEY_COVERAGE" and c["total_mismatches"] is None
    assert rep["payload_hashes"] is None and not rep["migration_ready"]
    assert {"converted vs original: converted duplicate keys == 0",
            "converted vs original: original-only keys == 0",
            "converted vs original: complete key coverage"} <= failed(rep)


def test_cli_original_duplicate_key(tmp_path):
    rows = three_rows() + [three_rows()[0]]
    code, rep = cli(tmp_path, rows, seed_rows=three_rows())      # DB has a unique constraint
    assert code == 1
    assert rep["converted_vs_original"]["original_duplicate_keys"] == 1
    assert "converted vs original: original duplicate keys == 0" in failed(rep)


def test_cli_converted_only_key(tmp_path):
    def rename(d):
        d.loc[2, "b_name"] = "Stranger"
    code, rep = cli(tmp_path, three_rows(), edit_conv=rename)
    c = rep["converted_vs_original"]
    assert code == 1 and c["converted_only_keys"] == 1 and c["original_only_keys"] == 1
    assert "converted vs original: converted-only keys == 0" in failed(rep)


def test_cli_extra_converted_row_is_converted_only(tmp_path):
    def extra(d):
        return pd.concat([d, d.iloc[[0]].assign(date="2030-01-01")], ignore_index=True)
    code, rep = cli(tmp_path, three_rows(), edit_conv=extra)
    c = rep["converted_vs_original"]
    assert code == 1 and not c["row_counts_equal"] and c["converted_only_keys"] == 1


def test_cli_reversed_corners_in_converted(tmp_path):
    def swap(d):
        d.loc[0, ["r_name", "b_name"]] = d.loc[0, ["b_name", "r_name"]].values
    code, rep = cli(tmp_path, three_rows(), edit_conv=swap)
    c = rep["converted_vs_original"]
    assert code == 1 and c["reversed_corner_keys"] == 1 and not c["complete_key_coverage"]


def test_cli_identical_keys_one_wrong_field(tmp_path):
    def wrong(d):
        d.loc[1, "winner"] = "D"
    code, rep = cli(tmp_path, three_rows(), edit_conv=wrong)
    c = rep["converted_vs_original"]
    assert code == 1 and c["complete_key_coverage"] and c["total_mismatches"] == 1
    assert c["mismatches"]["winner"] == 1 and c["samples_value_mismatch"][0]["column"] == "winner"


def test_hash_override_cannot_bypass_validation(tmp_path):
    def dup(d):
        d.iloc[2] = d.iloc[0]
    # Fixture hashes are made to match the bad file; validation must still fail.
    code, rep = cli(tmp_path, three_rows(), edit_conv=dup)
    assert rep["hashes"]["all_match"] is True and code == 1


def test_wrong_hash_pin_is_blocked_exit_2(tmp_path):
    code, rep = cli(tmp_path, three_rows(), hashes={"original": "0" * 64, "converted": "0" * 64})
    assert code == 2 and rep is None


def test_production_hash_pins_unchanged():
    assert b2.EXPECTED_HASHES == {
        "original": "09d939da18ad9192cfb9fd3d061812c89f01840557284e99f6193db5f533d100",
        "converted": "96ec2ac310378b181dfd5d9eae2b8116aeba0e3ace5d24fef050b326d0fcb80d"}


def test_compare_converted_never_drops_or_intersects():
    s = src_df(three_rows())
    conv = pd.DataFrame({"date": s["event_date"], "winner": s["winner"], "r_name": s["f_1_name"],
                         "r_url": s["f_1_url"], "b_name": s["f_2_name"], "b_url": s["f_2_url"],
                         "num_rounds": s["num_rounds"], "title_fight": s["title_fight"],
                         "weight_class": s["weight_class"], "gender": s["gender"], "result": s["result"],
                         "result_details": s["result_details"], "finish_round": s["finish_round"],
                         "finish_time": s["finish_time"]})
    assert b2.compare_converted(s, conv)["complete_key_coverage"]
    bad = pd.concat([conv.iloc[[0, 0, 1]]], ignore_index=True)       # 3 rows, 2 distinct keys
    r = b2.compare_converted(s, bad)
    assert not r["complete_key_coverage"] and r["exact_matched_keys"] == 1 and r["total_mismatches"] is None


# ---- per-corner URLs ------------------------------------------------------- #

@pytest.mark.parametrize("col,bad,side", [
    ("f_1_url", NAN, "missing_red_urls"), ("f_2_url", NAN, "missing_blue_urls"),
    ("f_1_url", "", "missing_red_urls"), ("f_2_url", "   ", "missing_blue_urls"),
    ("f_1_url", "0", "missing_red_urls"),
])
def test_cli_missing_corner_url_fails_even_if_fighter_has_other_valid_bout(tmp_path, col, bad, side):
    rows = three_rows() + [bout("2021-01-01", "A", "B", r_url=U("a"), b_url=U("b"), fight_url="x")]
    rows[0][col] = bad                     # fighter A/B still has a valid URL in bout 4
    code, rep = cli(tmp_path, rows)
    u = rep["corner_url_completeness"]
    assert code == 1 and u[side] == 1 and u["affected_bouts"] == 1
    assert len(u["samples"]) == 1 and rep["payload_hashes"] is None and not rep["migration_ready"]
    assert "source URLs: bouts with any missing/malformed corner URL == 0" in failed(rep)


def test_missing_url_is_never_inferred_in_payload():
    rows = three_rows()
    rows[0]["f_1_url"] = "  "
    s = src_df(rows)
    payload, _ = b2.build_fight_payload(s, {0: 1, 1: 2, 2: 3}, "p")
    assert payload[1]["r_source_fighter_url"] is None and payload[1]["b_source_fighter_url"] == U("b")


def test_complete_urls_and_identity_fixtures_still_ok():
    s = src_df(identity_rows())
    u = b2.corner_url_completeness(s)
    assert (u["missing_red_urls"], u["missing_blue_urls"], u["affected_bouts"]) == (0, 0, 0)
    _, _, fighters, ident = fighters_of(identity_rows())
    payload, summ = b2.build_fighter_payload(
        db_fighter_rows(["Bruno Silva", "Montserrat Rendon", "Montse Rendon"]), fighters, ident, "p")
    assert summ["held_rows"] == 1 and summ["shared_url_flagged_rows"] == 2 and len(payload) == 2


# ---- strict clocks --------------------------------------------------------- #

@pytest.mark.parametrize("clock,secs", [("0:00", 0), ("1:59", 119), ("5:00", 300), ("8:00", 480),
                                         ("15:49", 949)])
def test_valid_clocks(clock, secs):
    assert b2.parse_clock(clock) == secs


@pytest.mark.parametrize("clock", ["1:60", "1:99", "0:999", "abc", "1:5", "1:", ":30", "-1:30", "1:30:00", "1.5"])
def test_invalid_clocks_rejected(clock):
    assert b2.parse_clock(clock) is None


def test_malformed_clock_with_matching_duration_still_fails(tmp_path):
    rows = three_rows()
    rows[0]["finish_time"] = "1:99"
    rows[0]["fight_duration_minutes"] = 159 / 60          # duration "agrees" with the bad clock
    code, rep = cli(tmp_path, rows)
    assert code == 1 and rep["fight_payload_summary"]["unparseable_finish_time"] == 1
    assert "finish_time all parseable" in failed(rep)


def test_long_historical_clock_is_not_an_error(tmp_path):
    rows = three_rows()
    rows[0].update(result="Decision", result_details="Unanimous", finish_time="8:00",
                   num_rounds=1, fight_duration_minutes=8.0)
    code, rep = cli(tmp_path, rows)
    assert code == 0 and rep["fight_payload_summary"]["finish_time_over_300s"] == 1


# =========================================================================== #
# R2 — strict source fighter URL identity                                     #
# =========================================================================== #
GOOD = "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b"


def test_source_shaped_url_is_valid_and_unaltered():
    assert b2.classify_fighter_url(GOOD) == (GOOD, "valid")
    assert b2.classify_fighter_url("  " + GOOD + " ") == (GOOD, "valid")      # only padding is stripped
    assert b2.classify_fighter_url(U("anything"))[1] == "valid"


@pytest.mark.parametrize("v", [NAN, None, "", "   ", "0", "nan", "NULL", "none", "n/a"])
def test_missing_urls(v):
    assert b2.classify_fighter_url(v) == (None, "missing")


@pytest.mark.parametrize("v", [
    "not a URL",
    "ufcstats.com/fighter-details/9cdd2da1a9104a0b",                       # no scheme
    "https://ufcstats.com/fighter-details/9cdd2da1a9104a0b",               # scheme not seen in source
    "ftp://ufcstats.com/fighter-details/9cdd2da1a9104a0b",
    "http://example.com/fighter-details/9cdd2da1a9104a0b",                 # wrong host
    "http://www.ufcstats.com/fighter-details/9cdd2da1a9104a0b",
    "http://ufcstats.com.evil.com/fighter-details/9cdd2da1a9104a0b",       # hostname-prefix spoof
    "http://notufcstats.com/fighter-details/9cdd2da1a9104a0b",
    "http://ufcstats.com@evil.com/fighter-details/9cdd2da1a9104a0b",       # userinfo trick
    "http://evil.com@ufcstats.com/fighter-details/9cdd2da1a9104a0b",
    "http://ufcstats.com:8080/fighter-details/9cdd2da1a9104a0b",           # port
    "http://ufcstats.com/fighter-details/",                                # missing identifier
    "http://ufcstats.com/fighter-details",
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0",                 # 15 chars
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0bb",               # 17 chars
    "http://ufcstats.com/fighter-details/9CDD2DA1A9104A0B",                # uppercase
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0z",                # non-hex
    "http://ufcstats.com/fight-details/9cdd2da1a9104a0b",                  # wrong resource path
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b/",               # trailing slash
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b?x=1",            # query
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b#frag",           # fragment
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b?",               # bare '?'
    "http://ufcstats.com/fighter-details/9cdd2da1a9104a0b extra",
    "http://ufcstats.com//fighter-details/9cdd2da1a9104a0b",
])
def test_malformed_urls_rejected(v):
    assert b2.classify_fighter_url(v) == (None, "malformed")


def test_codex_exact_case_malformed_url_in_both_csvs(tmp_path):
    """One URL becomes 'not a URL' in BOTH files, fixture hashes updated to match."""
    def bad_orig(d):
        d.loc[0, "f_1_url"] = "not a URL"
    def bad_conv(d):
        d.loc[0, "r_url"] = "not a URL"
    code, rep = cli(tmp_path, three_rows(), edit_orig=bad_orig, edit_conv=bad_conv)
    u = rep["corner_url_completeness"]
    assert rep["hashes"]["all_match"] is True
    assert code == 1 and u["malformed_red_urls"] == 1 and u["missing_red_urls"] == 0
    assert u["affected_bouts"] == 1 and u["samples"][0]["red"] == "malformed"
    assert rep["migration_ready"] is False and rep["payload_hashes"] is None
    assert "source URLs: malformed red-corner (f_1_url) == 0" in failed(rep)


def test_malformed_blue_url_and_missing_are_counted_separately(tmp_path):
    def edit(d):
        d.loc[0, "f_2_url"] = "http://ufcstats.com.evil.com/fighter-details/9cdd2da1a9104a0b"
        d.loc[1, "f_1_url"] = "   "
    code, rep = cli(tmp_path, three_rows(), edit_orig=edit)
    u = rep["corner_url_completeness"]
    assert code == 1 and u["malformed_blue_urls"] == 1 and u["missing_red_urls"] == 1
    assert u["malformed_red_urls"] == 0 and u["missing_blue_urls"] == 0 and u["affected_bouts"] == 2


def test_same_malformed_text_for_two_fighters_makes_no_alias_group():
    rows = three_rows()
    rows[0]["f_1_url"] = "not a URL"
    rows[1]["f_1_url"] = "not a URL"
    s = src_df(rows)
    u = b2.corner_url_completeness(s)
    assert u["malformed_red_urls"] == 2
    _, cf, fighters, ident = fighters_of(rows)
    assert "not a URL" not in fighters and "not a URL" not in ident["names_by_url"]
    assert ident["urls_with_multiple_names"] == {}                  # A and C are not aliases
    payload, _ = b2.build_fight_payload(s, {0: 1, 1: 2, 2: 3}, "p")
    assert payload[1]["r_source_fighter_url"] is None and payload[2]["r_source_fighter_url"] is None


def test_malformed_url_is_not_repaired_from_name_or_other_bouts():
    rows = three_rows() + [bout("2021-01-01", "A", "B")]            # A has a valid URL elsewhere
    rows[0]["f_1_url"] = "garbage"
    s = src_df(rows)
    payload, _ = b2.build_fight_payload(s, {i: i + 1 for i in range(4)}, "p")
    assert payload[1]["r_source_fighter_url"] is None               # no inference from bout 4 / name


def test_realistic_bruno_and_rendon_urls_still_follow_policy():
    s = src_df(identity_rows())
    assert b2.corner_url_completeness(s)["affected_bouts"] == 0
    _, _, fighters, ident = fighters_of(identity_rows())
    assert set(ident["names_with_multiple_urls"]["Bruno Silva"]) == {U("bruno-fly"), U("bruno-mw")}
    assert ident["urls_with_multiple_names"][U("rendon")] == ["Montse Rendon", "Montserrat Rendon"]
    names = ["Bruno Silva", "Montserrat Rendon", "Montse Rendon"]
    payload, summ = b2.build_fighter_payload(db_fighter_rows(names), fighters, ident, "p")
    assert summ["held_rows"] == 1 and len(payload) == 2
    assert {p["source_fighter_url"] for p in payload.values()} == {U("rendon")}


def test_cli_realistic_identity_fixture_passes(tmp_path):
    code, rep = cli(tmp_path, identity_rows())
    assert code == 0 and rep["corner_url_completeness"]["affected_bouts"] == 0
