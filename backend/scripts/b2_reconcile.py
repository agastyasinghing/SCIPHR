"""
FTR-01B2-1 — deterministic, READ-ONLY source-to-database reconciliation.

This is a dry run.  It reads the original and converted UFC source CSVs plus the
database, reconciles them, and *proposes* the additive-column payloads described
in docs/FTR-01B2A_SOURCE_RECONCILIATION.md.  It writes nothing to the database,
modifies no input file, and contains no database-writing code path:

* every database statement goes through ``run_select`` which accepts only a
  single SELECT/SHOW statement;
* the connection is put into an explicit read-only transaction
  (``SET TRANSACTION READ ONLY`` on PostgreSQL, ``PRAGMA query_only`` on SQLite)
  and the effective setting is *verified* (``transaction_read_only = on``)
  before any data is read.  ``default_transaction_read_only`` connection options
  are deliberately not relied upon (the Supabase pooler ignored them);
* the transaction is always rolled back, never committed.

Usage (from the repo's backend/ directory):

    python -m scripts.b2_reconcile --original <csv> --converted <csv> --out report.json

Exit status: 0 = every assertion PASS (WARN allowed), 1 = at least one FAIL,
2 = blocked (input or database unavailable; no result is fabricated).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from urllib.parse import urlsplit
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd

# --------------------------------------------------------------------------- #
# Constants                                                                   #
# --------------------------------------------------------------------------- #

EXPECTED_HASHES = {
    "original": "09d939da18ad9192cfb9fd3d061812c89f01840557284e99f6193db5f533d100",
    "converted": "96ec2ac310378b181dfd5d9eae2b8116aeba0e3ace5d24fef050b326d0fcb80d",
}

# Expected values taken from docs/FTR-01B2A_SOURCE_RECONCILIATION.md (B2-A).
B2A_EXPECTED: Dict[str, Any] = {
    "source_bouts": 8231,
    "db_fights": 8231,
    "db_fighters": 2615,
    "source_fighter_urls": 2615,
    "source_fighter_names": 2615,
    "name_url_pairs": 2616,
    "matched": 8231,
    "result_category": {
        "DECISION": 3848, "KO_TKO": 2635, "SUBMISSION": 1626,
        "TKO_DOCTOR": 98, "DQ": 23, "NO_CONTEST": 1, "UNKNOWN": 0,
    },
    "decision_type": {"UNANIMOUS": 3001, "SPLIT": 786, "MAJORITY": 61},
    "division_std_set": 8044,
    "division_std_null": 187,
    "sex_by_url": {"F": 255, "M": 2360},
    "sex_basis": {"F_women_division": 255, "M_standard_bout": 2284,
                  "M_nonstandard_only": 76},
    "primary_division_set": 2539,
    "primary_division_null": 76,
    "moved_divisions": 778,
    "missing_physical": {"height": 41, "reach": 671, "age": 158, "weight": 18},
    "placeholder_career_blocks": 181,
    "finish_time_over_300s": 32,
    "fights_method_non_null": 0,
    "fighters_writable": 2614,
    "fighters_held": 1,
    "predictions_log": 9,
}

STANDARD_MENS = (
    "Flyweight", "Bantamweight", "Featherweight", "Lightweight", "Welterweight",
    "Middleweight", "Light Heavyweight", "Heavyweight",
)
STANDARD_WOMENS = (
    "Women's Strawweight", "Women's Flyweight", "Women's Bantamweight",
    "Women's Featherweight",
)
STANDARD_DIVISIONS = frozenset(STANDARD_MENS + STANDARD_WOMENS)
_TITLE_LABEL = re.compile(r"^UFC (" + "|".join(map(re.escape, STANDARD_MENS)) + r") Title$")
_TOURNAMENT_LABEL = re.compile(r"tournament", re.I)

CAREER_COLS = ("SlpM", "Str_Acc", "SApM", "Str_Def", "TD_Avg", "TD_Acc", "TD_Def", "Sub_Avg")
# The audit's "seven career stats" are every one of these except SApM.
SEVEN_CAREER = ("SlpM", "Str_Acc", "Str_Def", "TD_Avg", "TD_Acc", "TD_Def", "Sub_Avg")

BOUT_COLS = [
    "event_date", "f_1_name", "f_2_name", "f_1_url", "f_2_url", "winner",
    "weight_class", "gender", "result", "result_details", "finish_round",
    "finish_time", "num_rounds", "title_fight", "fight_url",
    "fight_duration_minutes",
]


def _corner_cols(n: int) -> List[str]:
    return (
        [f"f_{n}_fighter_height_cm", f"f_{n}_fighter_weight_lbs",
         f"f_{n}_fighter_reach_cm", f"f_{n}_fighter_dob", f"f_{n}_age"]
        + [f"f_{n}_fighter_{c}" for c in CAREER_COLS]
    )


ORIGINAL_USECOLS = BOUT_COLS + _corner_cols(1) + _corner_cols(2)
CONVERTED_USECOLS = [
    "date", "winner", "r_name", "r_url", "b_name", "b_url", "num_rounds",
    "title_fight", "weight_class", "gender", "result", "result_details",
    "finish_round", "finish_time",
]


class ReconcileError(RuntimeError):
    """Raised when the audit cannot proceed (hash mismatch, DB blocked, ...)."""


class ReadOnlyError(ReconcileError):
    """Raised when a read-only transaction cannot be established/verified."""


# --------------------------------------------------------------------------- #
# Small helpers                                                               #
# --------------------------------------------------------------------------- #

def isnull(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _s(v: Any) -> Optional[str]:
    return None if isnull(v) else str(v).strip()


def _num(v: Any) -> Optional[float]:
    if isnull(v):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_bool(v: Any) -> Optional[bool]:
    if isnull(v):
        return None
    t = str(v).strip().lower()
    if t in ("true", "1", "1.0", "t", "yes"):
        return True
    if t in ("false", "0", "0.0", "f", "no"):
        return False
    return None


def _to_date(v: Any) -> Optional[date]:
    if isnull(v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v).strip()[:10])


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stable_hash(payload: Dict[Any, Dict[str, Any]]) -> str:
    """SHA-256 over canonical JSON of {key: payload}, independent of dict order."""
    items = sorted(((str(k), v) for k, v in payload.items()), key=lambda kv: kv[0])
    blob = json.dumps(items, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def short_url(u: Optional[str]) -> Optional[str]:
    """Never print full source URLs in the report: keep only a short tail."""
    return None if u is None else "..." + u[-8:]


# --------------------------------------------------------------------------- #
# Source hash verification                                                    #
# --------------------------------------------------------------------------- #

def verify_hashes(original: str, converted: str,
                  expected: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    expected = EXPECTED_HASHES if expected is None else expected
    out = {}
    for label, path in (("original", original), ("converted", converted)):
        observed = sha256_file(path)
        out[label] = {"expected": expected[label], "observed": observed,
                      "match": observed == expected[label]}
    out["all_match"] = all(out[k]["match"] for k in ("original", "converted"))
    return out


# --------------------------------------------------------------------------- #
# Source loading                                                              #
# --------------------------------------------------------------------------- #

def load_source(path: str, usecols: List[str]) -> pd.DataFrame:
    """Read only the needed columns with pandas' DEFAULT NA tokens.

    This matches how the source was read by convert_golden_FULL.py and by the
    B2-A audit.  It matters: the 10 "missing" weight classes are the literal
    string ``NULL`` in the original file, which only the default NA list treats
    as missing (the converter's fillna(0) then turned them into ``'0'``).
    """
    df = pd.read_csv(path, usecols=usecols, low_memory=False)
    df["_row"] = range(len(df))
    return df


_INVALID_URL_TOKENS = {"", "0", "nan", "none", "null", "n/a", "na"}


def _clean_url(v: Any) -> Optional[str]:
    """Return a stripped non-empty source URL, else None.  Nothing is inferred."""
    t = _s(v)
    return None if t is None or t.lower() in _INVALID_URL_TOKENS else t


# Verified read-only against BOTH pinned CSVs (16,462 corner URLs each, 0 nulls):
# scheme http only, host ufcstats.com, path /fighter-details/<16 lowercase hex>,
# no query / fragment / port / userinfo / whitespace / trailing slash / uppercase.
FIGHTER_URL_SCHEME = "http"
FIGHTER_URL_HOST = "ufcstats.com"
_FIGHTER_URL_PATH = re.compile(r"/fighter-details/[0-9a-f]{16}")


def classify_fighter_url(v: Any) -> Tuple[Optional[str], str]:
    """-> (url or None, status) with status in {'valid', 'missing', 'malformed'}.

    Strict and deterministic; nothing is inferred or repaired.  Surrounding
    whitespace is stripped first (none exists in the source); a value that is
    empty/whitespace/NaN/a placeholder is *missing*; anything else that is not
    exactly the source shape is *malformed*.
    """
    t = _s(v)
    if t is None or t.lower() in _INVALID_URL_TOKENS:
        return None, "missing"
    try:
        sp = urlsplit(t)
        host_ok = sp.netloc == FIGHTER_URL_HOST          # rejects userinfo, port, spoofed/prefixed hosts
        ok = (sp.scheme == FIGHTER_URL_SCHEME and host_ok and not sp.query and not sp.fragment
              and _FIGHTER_URL_PATH.fullmatch(sp.path) is not None
              and t == f"{FIGHTER_URL_SCHEME}://{FIGHTER_URL_HOST}{sp.path}")   # no stray '?', '#', spaces
    except ValueError:
        ok = False
    return (t, "valid") if ok else (None, "malformed")


def prepare_source(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["date"] = df["event_date"].map(_to_date)
    for c in ("f_1_url", "f_2_url"):
        df[f"_raw_{c}"] = df[c]                          # untouched value, for converted comparison
        res = df[c].map(classify_fighter_url)
        df[f"{c}_status"] = res.map(lambda t: t[1])
        df[c] = res.map(lambda t: t[0]).astype(object)   # valid URL or None; never a malformed string
    return df


def corner_url_completeness(src: pd.DataFrame) -> Dict[str, Any]:
    """Each bout needs a valid source URL for BOTH corners (no cross-bout credit)."""
    st = {c: src[f"{c}_status"] for c in ("f_1_url", "f_2_url")}
    bad = (st["f_1_url"] != "valid") | (st["f_2_url"] != "valid")
    samples = [{"date": str(r["date"]), "r": _s(r["f_1_name"]), "b": _s(r["f_2_name"]),
                "red": r["f_1_url_status"], "blue": r["f_2_url_status"]}
               for _, r in src[bad].head(5).iterrows()]
    return {"missing_red_urls": int((st["f_1_url"] == "missing").sum()),
            "missing_blue_urls": int((st["f_2_url"] == "missing").sum()),
            "malformed_red_urls": int((st["f_1_url"] == "malformed").sum()),
            "malformed_blue_urls": int((st["f_2_url"] == "malformed").sum()),
            "affected_bouts": int(bad.sum()), "samples": samples,
            "accepted_format": f"{FIGHTER_URL_SCHEME}://{FIGHTER_URL_HOST}/fighter-details/<16 lowercase hex>"}


# --------------------------------------------------------------------------- #
# Pure classification rules                                                   #
# --------------------------------------------------------------------------- #

def classify_result(result: Any, winner: Any) -> str:
    r, w = _s(result), _s(winner)
    if r == "Could Not Continue" and w == "No Contest":
        return "NO_CONTEST"
    return {
        "KO/TKO": "KO_TKO",
        "TKO - Doctor's Stoppage": "TKO_DOCTOR",
        "Submission": "SUBMISSION",
        "DQ": "DQ",
        "Decision": "DECISION",
        "Decision - Unanimous": "DECISION",
        "Decision - Split": "DECISION",
    }.get(r or "", "UNKNOWN")


def decision_type(result: Any, details: Any) -> Optional[str]:
    if classify_result(result, None) != "DECISION":
        return None
    r = _s(result)
    if r == "Decision - Unanimous":
        return "UNANIMOUS"
    if r == "Decision - Split":
        return "SPLIT"
    d = (_s(details) or "").lower()
    for token, label in (("unanimous", "UNANIMOUS"), ("split", "SPLIT"), ("majority", "MAJORITY")):
        if d.startswith(token):
            return label
    return None  # unrecognised -> reported as an exception, never guessed


def classify_division(label: Any) -> Tuple[Optional[str], str]:
    """-> (division_std, division_basis).  Never guesses."""
    s = _s(label)
    if s is None:
        return None, "source_missing"
    if s in STANDARD_DIVISIONS:
        return s, "standard_label"
    m = _TITLE_LABEL.match(s)
    if m:
        return m.group(1), "label_embedded_division"
    if s in ("Open Weight", "Catch Weight"):
        return None, "open_or_catch_weight"
    if _TOURNAMENT_LABEL.search(s) or s == "Nieznana":
        return None, "tournament_or_unrecognised_label"
    return None, "unrecognised_label"


_CLOCK = re.compile(r"(\d{1,3}):([0-5]\d)")


def parse_clock(v: Any) -> Optional[int]:
    """Strict ``m:ss``: seconds are exactly two digits in [00, 59].

    No five-minute cap is imposed (early no-round-limit bouts run longer).
    Malformed text (``1:60``, ``1:99``, ``0:999``, ``abc``) returns None so the
    caller can report it; it is never silently converted.
    """
    s = _s(v)
    if s is None:
        return None
    m = _CLOCK.fullmatch(s)
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


# --------------------------------------------------------------------------- #
# Bout reconciliation                                                         #
# --------------------------------------------------------------------------- #

def _sample(lst: List[Any], n: int = 5) -> List[Any]:
    return lst[:n]


def reconcile_bouts(src: pd.DataFrame, db_fights: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Exact one-to-one match on (date, r_name, b_name) with winner/class guards."""
    db_index: Dict[Tuple, List[Dict[str, Any]]] = defaultdict(list)
    for f in db_fights:
        db_index[(f["date"], f["r_name"], f["b_name"])].append(f)

    src_keys = [(r["date"], _s(r["f_1_name"]), _s(r["f_2_name"])) for _, r in src.iterrows()]
    src_counts = Counter(src_keys)
    db_dups = [k for k, v in db_index.items() if len(v) > 1]
    src_dups = [k for k, c in src_counts.items() if c > 1]

    matched: Dict[int, int] = {}          # src _row -> db id
    claimed: Counter = Counter()
    unmatched_src, ambiguous, reversed_corner = [], [], []
    winner_fail, class_fail = [], []

    for (idx, row), key in zip(src.iterrows(), src_keys):
        hits = db_index.get(key, [])
        if not hits:
            rev = (key[0], key[2], key[1])
            (reversed_corner if rev in db_index else unmatched_src).append(key)
            continue
        if len(hits) > 1:
            ambiguous.append(key)
            continue
        db = hits[0]
        claimed[db["id"]] += 1
        matched[int(row["_row"])] = db["id"]
        w_src = _s(row["winner"]) if not isnull(row["winner"]) else "0"
        if w_src != (db["winner"] if db["winner"] is not None else "0"):
            winner_fail.append(key)
        c_src = _s(row["weight_class"]) if not isnull(row["weight_class"]) else "0"
        if c_src != (db["weight_class"] if db["weight_class"] is not None else "0"):
            class_fail.append(key)

    double_claim = [i for i, c in claimed.items() if c > 1]
    unmatched_db = [f for f in db_fights if f["id"] not in claimed]
    exact = (not unmatched_src and not unmatched_db and not ambiguous
             and not reversed_corner and not src_dups and not db_dups
             and not double_claim and len(matched) == len(src) == len(db_fights))
    fmt = lambda k: {"date": str(k[0]), "r": k[1], "b": k[2]}  # noqa: E731
    return {
        "source_bouts": len(src), "db_fights": len(db_fights),
        "matched": len(matched), "exact_one_to_one": exact,
        "unmatched_source": len(unmatched_src), "unmatched_db": len(unmatched_db),
        "ambiguous": len(ambiguous), "reversed_corner": len(reversed_corner),
        "duplicate_source_keys": len(src_dups), "duplicate_db_keys": len(db_dups),
        "db_rows_claimed_twice": len(double_claim),
        "winner_guard_failures": len(winner_fail),
        "weight_class_guard_failures": len(class_fail),
        "samples": {
            "unmatched_source": [fmt(k) for k in _sample(unmatched_src)],
            "unmatched_db": [fmt((f["date"], f["r_name"], f["b_name"])) for f in _sample(unmatched_db)],
            "ambiguous": [fmt(k) for k in _sample(ambiguous)],
            "reversed_corner": [fmt(k) for k in _sample(reversed_corner)],
            "duplicate_source_keys": [fmt(k) for k in _sample(src_dups)],
            "winner_guard_failures": [fmt(k) for k in _sample(winner_fail)],
            "weight_class_guard_failures": [fmt(k) for k in _sample(class_fail)],
        },
        "_matched": matched,           # internal: src _row -> db fight id
    }


# --------------------------------------------------------------------------- #
# Fight payload                                                               #
# --------------------------------------------------------------------------- #

def build_fight_payload(src: pd.DataFrame, matched: Dict[int, int],
                        provenance: str) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Any]]:
    payload: Dict[int, Dict[str, Any]] = {}
    cats, dtypes, bases = Counter(), Counter(), Counter()
    over_300 = dur_mismatch = bad_clock = bad_decision = unreliable = title_conflict = 0
    for _, r in src.iterrows():
        db_id = matched.get(int(r["_row"]))
        if db_id is None:
            continue
        cat = classify_result(r["result"], r["winner"])
        dtype = decision_type(r["result"], r["result_details"])
        div, basis = classify_division(r["weight_class"])
        fr = _num(r["finish_round"])
        ft = parse_clock(r["finish_time"])
        dur_min = _num(r["fight_duration_minutes"])
        dur = None if dur_min is None else int(round(dur_min * 60))
        rounds = _num(r["num_rounds"])
        flag = None if rounds is None else ("unreliable" if rounds in (0, 1, 2) else "ok")
        title = _to_bool(r["title_fight"])
        cats[cat] += 1
        bases[basis] += 1
        if cat == "DECISION":
            dtypes[dtype or "UNRECOGNISED"] += 1
            bad_decision += dtype is None
        if ft is None and not isnull(r["finish_time"]):
            bad_clock += 1
        if ft is not None and ft > 300:
            over_300 += 1
        if ft is not None and fr is not None and dur is not None \
                and abs(((int(fr) - 1) * 300 + ft) - dur) > 1:
            dur_mismatch += 1
        unreliable += flag == "unreliable"
        title_conflict += bool(_TITLE_LABEL.match(_s(r["weight_class"]) or "") and title is False)
        payload[db_id] = {
            "source_fight_url": _clean_url(r["fight_url"]),
            "r_source_fighter_url": r["f_1_url"],
            "b_source_fighter_url": r["f_2_url"],
            "result_category": cat,
            "decision_type": dtype,
            "finish_round": None if fr is None else int(fr),
            "finish_time_seconds": ft,
            "duration_seconds": dur,
            "scheduled_rounds": None if rounds is None else int(rounds),
            "scheduled_rounds_flag": flag,
            "division_std": div,
            "division_basis": basis,
            "bout_sex_tag": _s(r["gender"]),
            "is_title_bout": title,
            "source_provenance": provenance,
        }
    summary = {
        "rows": len(payload),
        "result_category": dict(cats),
        "decision_type": dict(dtypes),
        "unrecognised_decision_type": bad_decision,
        "division_basis": dict(bases),
        "division_std_set": sum(1 for p in payload.values() if p["division_std"]),
        "division_std_null": sum(1 for p in payload.values() if not p["division_std"]),
        "finish_time_over_300s": over_300,
        "unparseable_finish_time": bad_clock,
        "duration_identity_mismatch": dur_mismatch,
        "scheduled_rounds_unreliable": unreliable,
        "title_label_vs_flag_conflicts": title_conflict,
        "column_non_null_counts": {
            k: sum(1 for p in payload.values() if p[k] is not None)
            for k in next(iter(payload.values()), {}).keys()
        },
    }
    return payload, summary


# --------------------------------------------------------------------------- #
# Fighter-level derivation (by SOURCE URL — never by name)                    #
# --------------------------------------------------------------------------- #

def corner_frame(src: pd.DataFrame) -> pd.DataFrame:
    frames = []
    for n, other in ((1, 2), (2, 1)):
        d = pd.DataFrame({
            "_row": src["_row"], "date": src["date"],
            "name": src[f"f_{n}_name"], "url": src[f"f_{n}_url"],
            "gender": src["gender"], "label": src["weight_class"],
            "height": src[f"f_{n}_fighter_height_cm"],
            "weight": src[f"f_{n}_fighter_weight_lbs"],
            "reach": src[f"f_{n}_fighter_reach_cm"],
            "dob": src[f"f_{n}_fighter_dob"], "age": src[f"f_{n}_age"],
            "opp_url": src[f"f_{other}_url"],
        })
        for c in CAREER_COLS:
            d[c] = src[f"f_{n}_fighter_{c}"]
        frames.append(d)
    cf = pd.concat(frames, ignore_index=True)
    std = cf["label"].map(classify_division)
    cf["division_std"] = std.map(lambda t: t[0])
    return cf.sort_values(["date", "_row"], kind="mergesort").reset_index(drop=True)


def derive_fighters(cf: pd.DataFrame) -> Dict[str, Dict[str, Any]]:
    """One record per source fighter URL."""
    out: Dict[str, Dict[str, Any]] = {}
    for url, g in cf.groupby("url", sort=True):
        rows = g.to_dict("records")
        latest = rows[-1]
        divs_by_bout = [r["division_std"] for r in rows if r["division_std"]]
        is_f = any(_s(r["gender"]) == "F" or (r["division_std"] or "").startswith("Women's")
                   for r in rows)
        any_womens_div = any((r["division_std"] or "").startswith("Women's") for r in rows)
        if is_f:
            sex, sex_basis = "F", "F_women_division" if any_womens_div else "F_gender_tag_only"
        elif divs_by_bout:
            sex, sex_basis = "M", "M_standard_bout"
        else:
            sex, sex_basis = "M", "M_nonstandard_only"      # weakest evidence
        std_rows = [r for r in rows if r["division_std"]]
        if std_rows:
            last_date = std_rows[-1]["date"]
            last_divs = {r["division_std"] for r in std_rows if r["date"] == last_date}
            if len(last_divs) == 1:
                primary, pbasis = next(iter(last_divs)), "most_recent_standard_bout"
            else:
                primary, pbasis = None, "ambiguous_same_day_divisions"
        else:
            primary, pbasis = None, "no_standard_division_bout"
        fought: List[str] = []
        for d in divs_by_bout:
            if d not in fought:
                fought.append(d)
        seven = [_num(latest[c]) for c in SEVEN_CAREER]
        if all(v is None for v in seven):
            career = "source_nan"
        elif all(v == 0 for v in seven if v is not None) and all(v is not None for v in seven):
            career = "source_placeholder_zero"
        else:
            career = "source_values"
        def varies(col: str) -> bool:
            vals = {("nan" if isnull(r[col]) else str(r[col])) for r in rows}
            return len(vals) > 1
        out[url] = {
            "names": sorted({_s(r["name"]) for r in rows if _s(r["name"])}),
            "latest_name": _s(latest["name"]),
            "bouts": len(rows),
            "sex": sex, "sex_basis": sex_basis,
            "primary_division": primary, "primary_division_basis": pbasis,
            "divisions_fought": fought,
            "height_cm_src": _num(latest["height"]), "reach_cm_src": _num(latest["reach"]),
            "age_src": _num(latest["age"]), "weight_lbs_src": _num(latest["weight"]),
            "career_block_basis": career,
            "physical_varies": [c for c in ("height", "reach", "weight", "dob") if varies(c)],
            "physical_recoverable_from_other_row": [
                c for c in ("height", "reach", "age", "weight")
                if isnull(latest[c]) and any(not isnull(r[c]) for r in rows)],
            "career_all_seven_zero_every_row": all(
                all(_num(r[c]) == 0 for c in SEVEN_CAREER) for r in rows),
            "sex_m_with_f_division": False,  # filled in cross-sex check
        }
    return out


def cross_sex_check(src: pd.DataFrame, fighters: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    cross = []
    for _, r in src.iterrows():
        a, b = fighters.get(_s(r["f_1_url"])), fighters.get(_s(r["f_2_url"]))
        if a and b and a["sex"] != b["sex"]:
            cross.append({"date": str(r["date"]), "r": _s(r["f_1_name"]), "b": _s(r["f_2_name"])})
    return {"cross_sex_bouts": len(cross), "samples": cross[:5]}


# --------------------------------------------------------------------------- #
# Identity (name <-> source URL) and DB-fighter mapping                       #
# --------------------------------------------------------------------------- #

def identity_inventory(cf: pd.DataFrame) -> Dict[str, Any]:
    names_by_url: Dict[str, set] = defaultdict(set)
    urls_by_name: Dict[str, set] = defaultdict(set)
    for name, url in set(zip(cf["name"].map(_s), cf["url"].map(_s))):
        if name and url:
            names_by_url[url].add(name)
            urls_by_name[name].add(url)
    shared_name = {n: sorted(u) for n, u in urls_by_name.items() if len(u) > 1}
    multi_name_url = {u: sorted(n) for u, n in names_by_url.items() if len(n) > 1}
    return {
        "names_by_url": names_by_url, "urls_by_name": urls_by_name,
        "distinct_urls": len(names_by_url), "distinct_names": len(urls_by_name),
        "name_url_pairs": sum(len(v) for v in names_by_url.values()),
        "names_with_multiple_urls": shared_name,
        "urls_with_multiple_names": multi_name_url,
    }


def build_fighter_payload(db_fighters: List[Dict[str, Any]],
                          fighters: Dict[str, Dict[str, Any]],
                          ident: Dict[str, Any], provenance: str
                          ) -> Tuple[Dict[int, Dict[str, Any]], Dict[str, Any]]:
    payload: Dict[int, Dict[str, Any]] = {}
    held, flagged, no_source = [], [], []
    for f in db_fighters:
        urls = ident["urls_by_name"].get(f["name"], set())
        if not urls:
            no_source.append(f["name"])
            continue
        if len(urls) > 1:
            held.append({"db_id": f["id"], "name": f["name"],
                         "flag": "NAME_SHARED_BY_MULTIPLE_SOURCE_URLS",
                         "source_urls": sorted(short_url(u) for u in urls)})
            continue
        url = next(iter(urls))
        d = fighters[url]
        flag = None
        if len(ident["names_by_url"][url]) > 1:
            flag = "SOURCE_URL_UNDER_MULTIPLE_NAMES"
            flagged.append({"db_id": f["id"], "name": f["name"], "flag": flag,
                            "source_url": short_url(url),
                            "other_names": sorted(ident["names_by_url"][url] - {f["name"]})})
        payload[f["id"]] = {
            "source_fighter_url": url,
            "sex": d["sex"], "sex_basis": d["sex_basis"],
            "primary_division": d["primary_division"],
            "primary_division_basis": d["primary_division_basis"],
            "divisions_fought": d["divisions_fought"],
            "height_cm_src": d["height_cm_src"], "reach_cm_src": d["reach_cm_src"],
            "age_src": d["age_src"], "weight_lbs_src": d["weight_lbs_src"],
            "career_block_basis": d["career_block_basis"],
            "identity_flag": flag,
            "source_provenance": provenance,
        }
    sexes = Counter(p["sex"] for p in payload.values())
    summary = {
        "db_fighters": len(db_fighters),
        "writable_rows": len(payload),
        "held_rows": len(held), "held": held,
        "shared_url_flagged_rows": len(flagged), "shared_url_flagged": flagged,
        "db_fighters_without_source_name_match": len(no_source),
        "sex_writable_rows": dict(sexes),
        "sex_basis_writable_rows": dict(Counter(p["sex_basis"] for p in payload.values())),
        "primary_division_set": sum(1 for p in payload.values() if p["primary_division"]),
        "primary_division_null": sum(1 for p in payload.values() if not p["primary_division"]),
        "primary_division_basis": dict(Counter(p["primary_division_basis"] for p in payload.values())),
        "weak_evidence_rows": {
            "M_nonstandard_only": sum(1 for p in payload.values() if p["sex_basis"] == "M_nonstandard_only"),
            "F_gender_tag_only": sum(1 for p in payload.values() if p["sex_basis"] == "F_gender_tag_only"),
            "no_standard_division_bout": sum(1 for p in payload.values() if p["primary_division_basis"] == "no_standard_division_bout"),
        },
        "career_block_basis": dict(Counter(p["career_block_basis"] for p in payload.values())),
        "physical_unavailable_rows": {
            "height": sum(1 for p in payload.values() if p["height_cm_src"] is None),
            "reach": sum(1 for p in payload.values() if p["reach_cm_src"] is None),
            "age": sum(1 for p in payload.values() if p["age_src"] is None),
            "weight": sum(1 for p in payload.values() if p["weight_lbs_src"] is None),
        },
    }
    return payload, summary


def db_physical_comparison(db_fighters: List[Dict[str, Any]], fighters: Dict[str, Dict[str, Any]],
                           ident: Dict[str, Any]) -> Dict[str, Any]:
    """DB legacy physicals must equal source with NaN->0 (weight NaN->185)."""
    mism = Counter()
    checked = 0
    zero_db, zero_src = set(), set()
    for f in db_fighters:
        urls = ident["urls_by_name"].get(f["name"], set())
        if len(urls) != 1:
            continue
        url = next(iter(urls))
        if len(ident["names_by_url"][url]) != 1:
            continue
        d = fighters[url]
        checked += 1
        for col, key, default in (("height_cm", "height_cm_src", 0.0), ("reach_cm", "reach_cm_src", 0.0),
                                  ("age", "age_src", 0.0), ("weight_lbs", "weight_lbs_src", 185.0)):
            exp = d[key] if d[key] is not None else default
            got = f.get(col)
            if got is None or abs(float(got) - exp) > 1e-6:
                mism[col] += 1
        if all((f.get(c) or 0) == 0 for c in ("slpm", "str_acc", "str_def", "td_avg", "td_acc", "td_def", "sub_avg")):
            zero_db.add(f["name"])
        if d["career_block_basis"] == "source_placeholder_zero":
            zero_src.add(f["name"])
    return {"fighters_compared": checked, "mismatches": dict(mism),
            "db_all_seven_zero": len(zero_db), "source_placeholder_blocks": len(zero_src),
            "zero_sets_equal": zero_db == zero_src}


# --------------------------------------------------------------------------- #
# Converted-vs-original cross-check                                           #
# --------------------------------------------------------------------------- #

def _norm(v: Any, col: str) -> str:
    if col == "title_fight":
        b = _to_bool(v)
        return "0" if b is None else ("1" if b else "0")
    if isnull(v):
        return "0"
    f = _num(v)
    if f is not None and col in ("finish_round", "num_rounds"):
        return repr(float(f))
    return str(v).strip()


def compare_converted(orig: pd.DataFrame, conv: pd.DataFrame) -> Dict[str, Any]:
    """Complete key reconciliation first; values are compared only afterwards.

    Natural key = (date, red name, blue name).  Nothing is hidden: no
    drop_duplicates, no inner join, no intersection-only comparison.
    """
    pairs = [("f_1_name", "r_name"), ("f_2_name", "b_name"), ("f_1_url", "r_url"),
             ("f_2_url", "b_url"), ("winner", "winner"), ("weight_class", "weight_class"),
             ("gender", "gender"), ("result", "result"), ("result_details", "result_details"),
             ("finish_round", "finish_round"), ("finish_time", "finish_time"),
             ("num_rounds", "num_rounds"), ("title_fight", "title_fight")]
    o_keys = [(r["date"], _s(r["f_1_name"]), _s(r["f_2_name"])) for _, r in orig.iterrows()]
    c_keys = [(_to_date(r["date"]), _s(r["r_name"]), _s(r["b_name"])) for _, r in conv.iterrows()]
    oc, cc = Counter(o_keys), Counter(c_keys)
    o_dups = sorted((k for k, n in oc.items() if n > 1), key=str)
    c_dups = sorted((k for k, n in cc.items() if n > 1), key=str)
    o_only = sorted((k for k in oc if k not in cc), key=str)
    c_only = sorted((k for k in cc if k not in oc), key=str)
    rev = [k for k in o_only if (k[0], k[2], k[1]) in cc]          # informational
    exact = sum(1 for k, n in oc.items() if n == 1 and cc.get(k) == 1)
    complete = (len(orig) == len(conv) and not o_dups and not c_dups
                and not o_only and not c_only and exact == len(orig))
    fmt = lambda k: {"date": str(k[0]), "r": k[1], "b": k[2]}  # noqa: E731
    rep: Dict[str, Any] = {
        "rows_original": len(orig), "rows_converted": len(conv),
        "row_counts_equal": len(orig) == len(conv),
        "original_duplicate_keys": len(o_dups), "converted_duplicate_keys": len(c_dups),
        "original_only_keys": len(o_only), "converted_only_keys": len(c_only),
        "reversed_corner_keys": len(rev),
        "exact_matched_keys": exact, "complete_key_coverage": complete,
        "samples": {"original_duplicate_keys": [fmt(k) for k in o_dups[:5]],
                    "converted_duplicate_keys": [fmt(k) for k in c_dups[:5]],
                    "original_only_keys": [fmt(k) for k in o_only[:5]],
                    "converted_only_keys": [fmt(k) for k in c_only[:5]]},
    }
    if not complete:                       # values are meaningless without a bijection
        rep.update(value_comparison="SKIPPED_INCOMPLETE_KEY_COVERAGE",
                   mismatches=None, total_mismatches=None)
        return rep
    o = orig.assign(_k=o_keys).set_index("_k")
    c = conv.assign(_k=c_keys).set_index("_k").reindex(o.index)     # unique keys: safe 1:1 alignment
    mism, samples = {}, []
    for ocol, ccol in pairs:
        a = o[f"_raw_{ocol}" if f"_raw_{ocol}" in o.columns else ocol].map(lambda v: _norm(v, ocol))
        b = c[ccol].map(lambda v: _norm(v, ocol))
        diff = a != b
        mism[ocol] = int(diff.sum())
        samples += [{"column": ocol, "date": str(k[0]), "r": k[1], "b": k[2]} for k in a[diff].index[:2]]
    rep.update(value_comparison="COMPLETE", mismatches=mism,
               total_mismatches=sum(mism.values()), samples_value_mismatch=samples[:5])
    return rep


# --------------------------------------------------------------------------- #
# Database access — SELECT only, explicit read-only transaction               #
# --------------------------------------------------------------------------- #

_SELECT_ONLY = re.compile(r"^\s*(SELECT|SHOW)\b", re.IGNORECASE)

FIGHT_SQL = "SELECT id, r_name, b_name, date, winner, weight_class, method FROM fights"
FIGHTER_SQL = (
    "SELECT id, name, weight_lbs, height_cm, reach_cm, age, wins, losses, draws, "
    "slpm, str_acc, str_def, td_avg, td_acc, td_def, sub_avg FROM fighters"
)


def begin_read_only(conn) -> str:
    """Start an explicit read-only transaction and verify it took effect."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")   # first statement of the txn
        state = conn.exec_driver_sql("SHOW transaction_read_only").scalar()
        if str(state).lower() != "on":
            conn.rollback()
            raise ReadOnlyError("transaction_read_only is not 'on'; refusing to read")
        return "transaction_read_only=on"
    if dialect == "sqlite":
        conn.exec_driver_sql("PRAGMA query_only = ON")
        state = conn.exec_driver_sql("PRAGMA query_only").scalar()
        if int(state) != 1:
            conn.rollback()
            raise ReadOnlyError("sqlite query_only is not enabled; refusing to read")
        return "sqlite query_only=1"
    raise ReadOnlyError(f"unsupported dialect {dialect!r}")


def run_select(conn, sql: str) -> List[Dict[str, Any]]:
    if not _SELECT_ONLY.match(sql) or ";" in sql.strip().rstrip(";"):
        raise ReadOnlyError("only a single SELECT/SHOW statement is permitted")
    res = conn.exec_driver_sql(sql)
    cols = list(res.keys())
    return [dict(zip(cols, row)) for row in res.fetchall()]


def load_db(conn) -> Dict[str, Any]:
    """Read everything needed (no latest_features, no predictions content)."""
    mode = begin_read_only(conn)
    fights = run_select(conn, FIGHT_SQL)
    for f in fights:
        f["date"] = _to_date(f["date"])
    fighters = run_select(conn, FIGHTER_SQL)
    pl = run_select(conn, "SELECT COUNT(*) AS n FROM predictions_log")[0]["n"]
    return {"read_only_mode": mode, "fights": fights, "fighters": fighters,
            "predictions_log": int(pl)}


# --------------------------------------------------------------------------- #
# Assertions                                                                  #
# --------------------------------------------------------------------------- #

class Assertions:
    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []

    def eq(self, name: str, expected: Any, observed: Any, warn: bool = False) -> None:
        ok = expected == observed
        self.items.append({"name": name, "expected": expected, "observed": observed,
                           "status": "PASS" if ok else ("WARN" if warn else "FAIL")})

    def true(self, name: str, observed: bool) -> None:
        self.eq(name, True, bool(observed))

    @property
    def failed(self) -> int:
        return sum(1 for i in self.items if i["status"] == "FAIL")

    @property
    def warned(self) -> int:
        return sum(1 for i in self.items if i["status"] == "WARN")


# --------------------------------------------------------------------------- #
# Orchestration                                                               #
# --------------------------------------------------------------------------- #

def reconcile(original: pd.DataFrame, converted: Optional[pd.DataFrame],
              db: Dict[str, Any], hashes: Dict[str, Any],
              expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Pure function over already-loaded data; returns the report dict."""
    expected = expected or {}
    A = Assertions()
    src = prepare_source(original)
    short = hashes["original"]["observed"][:8] if hashes else "unknown"
    provenance = f"ufcstats_scrape_golden_csv@sha256:{short}"

    A.true("source file hashes match B2-A", hashes.get("all_match", False) if hashes else False)

    bouts = reconcile_bouts(src, db["fights"])
    matched = bouts.pop("_matched")
    A.true("bouts: exact one-to-one match", bouts["exact_one_to_one"])
    for k in ("unmatched_source", "unmatched_db", "ambiguous", "reversed_corner",
              "duplicate_source_keys", "duplicate_db_keys", "db_rows_claimed_twice",
              "winner_guard_failures", "weight_class_guard_failures"):
        A.eq(f"bouts: {k} == 0", 0, bouts[k])

    fight_payload, fsum = build_fight_payload(src, matched, provenance)
    A.eq("result_category UNKNOWN == 0", 0, fsum["result_category"].get("UNKNOWN", 0))
    A.eq("decision types all recognised", 0, fsum["unrecognised_decision_type"])
    A.eq("finish_time all parseable", 0, fsum["unparseable_finish_time"])
    A.eq("duration identity mismatches == 0", 0, fsum["duration_identity_mismatch"])
    A.eq("division_basis unrecognised_label == 0", 0, fsum["division_basis"].get("unrecognised_label", 0))

    cf = corner_frame(src)
    fighters = derive_fighters(cf)
    ident = identity_inventory(cf)
    xs = cross_sex_check(src, fighters)
    A.eq("cross-sex bouts == 0", 0, xs["cross_sex_bouts"])
    A.eq("fighters whose physicals vary across rows == 0", 0,
         sum(1 for d in fighters.values() if d["physical_varies"]))
    A.eq("physicals recoverable from another row == 0", 0,
         sum(1 for d in fighters.values() if d["physical_recoverable_from_other_row"]))

    fighter_payload, gsum = build_fighter_payload(db["fighters"], fighters, ident, provenance)
    phys_cmp = db_physical_comparison(db["fighters"], fighters, ident)
    A.eq("DB legacy physicals == source (NaN->0/185): mismatches", {}, phys_cmp["mismatches"])
    A.true("DB all-zero career set == source placeholder set", phys_cmp["zero_sets_equal"])

    # Converted-source completeness: a missing converted file is itself a failure.
    conv_report = None
    A.true("converted source provided", converted is not None)
    if converted is not None:
        conv_report = compare_converted(src, converted)
        A.eq("converted vs original: row counts equal", True, conv_report["row_counts_equal"])
        A.eq("converted vs original: original duplicate keys == 0", 0, conv_report["original_duplicate_keys"])
        A.eq("converted vs original: converted duplicate keys == 0", 0, conv_report["converted_duplicate_keys"])
        A.eq("converted vs original: original-only keys == 0", 0, conv_report["original_only_keys"])
        A.eq("converted vs original: converted-only keys == 0", 0, conv_report["converted_only_keys"])
        A.eq("converted vs original: every key matched exactly once", len(src), conv_report["exact_matched_keys"])
        A.true("converted vs original: complete key coverage", conv_report["complete_key_coverage"])
        A.eq("converted vs original: value mismatches == 0 (after complete key match)", 0,
             conv_report["total_mismatches"] if conv_report["total_mismatches"] is not None
             else "NOT_COMPARED_INCOMPLETE_KEYS")

    urls = corner_url_completeness(src)
    A.eq("source URLs: missing red-corner (f_1_url) == 0", 0, urls["missing_red_urls"])
    A.eq("source URLs: missing blue-corner (f_2_url) == 0", 0, urls["missing_blue_urls"])
    A.eq("source URLs: malformed red-corner (f_1_url) == 0", 0, urls["malformed_red_urls"])
    A.eq("source URLs: malformed blue-corner (f_2_url) == 0", 0, urls["malformed_blue_urls"])
    A.eq("source URLs: bouts with any missing/malformed corner URL == 0", 0, urls["affected_bouts"])

    method_non_null = sum(1 for f in db["fights"] if f.get("method") is not None)
    miss = gsum["physical_unavailable_rows"]
    per_url_missing = {
        "height": sum(1 for d in fighters.values() if d["height_cm_src"] is None),
        "reach": sum(1 for d in fighters.values() if d["reach_cm_src"] is None),
        "age": sum(1 for d in fighters.values() if d["age_src"] is None),
        "weight": sum(1 for d in fighters.values() if d["weight_lbs_src"] is None),
    }
    sex_by_url = dict(Counter(d["sex"] for d in fighters.values()))
    sex_basis_by_url = dict(Counter(d["sex_basis"] for d in fighters.values()))
    prim_set = sum(1 for d in fighters.values() if d["primary_division"])
    moved = sum(1 for d in fighters.values() if len(d["divisions_fought"]) > 1)
    placeholder = sum(1 for d in fighters.values() if d["career_block_basis"] == "source_placeholder_zero")

    observed = {
        "source_bouts": len(src), "db_fights": len(db["fights"]),
        "db_fighters": len(db["fighters"]), "source_fighter_urls": ident["distinct_urls"],
        "source_fighter_names": ident["distinct_names"], "name_url_pairs": ident["name_url_pairs"],
        "matched": bouts["matched"], "result_category": fsum["result_category"],
        "decision_type": fsum["decision_type"], "division_std_set": fsum["division_std_set"],
        "division_std_null": fsum["division_std_null"], "sex_by_url": sex_by_url,
        "sex_basis": sex_basis_by_url, "primary_division_set": prim_set,
        "primary_division_null": len(fighters) - prim_set, "moved_divisions": moved,
        "missing_physical": per_url_missing, "placeholder_career_blocks": placeholder,
        "finish_time_over_300s": fsum["finish_time_over_300s"],
        "fights_method_non_null": method_non_null,
        "fighters_writable": gsum["writable_rows"], "fighters_held": gsum["held_rows"],
        "predictions_log": db["predictions_log"],
    }
    for key, exp in expected.items():
        obs = observed.get(key)
        if isinstance(exp, dict) and isinstance(obs, dict):
            obs = {k: obs.get(k, 0) for k in exp}      # compare the expected keys only
        A.eq(f"B2-A expected: {key}", exp, obs, warn=(key == "predictions_log"))

    # Identity exception inventory
    bruno = {n: [short_url(u) for u in us] for n, us in ident["names_with_multiple_urls"].items()}
    rendon = {short_url(u): ns for u, ns in ident["urls_with_multiple_names"].items()}
    identity = {
        "names_with_multiple_urls": {n: {"urls": v, "proposed_flag": "NAME_SHARED_BY_MULTIPLE_SOURCE_URLS",
                                         "action": "HOLD fighter-level write (H1)"} for n, v in bruno.items()},
        "urls_with_multiple_names": {u: {"names": ns, "proposed_flag": "SOURCE_URL_UNDER_MULTIPLE_NAMES",
                                         "action": "write attributes; do not merge/rename (H2)"} for u, ns in rendon.items()},
        "held_db_rows": gsum["held"], "shared_url_db_rows": gsum["shared_url_flagged"],
        "db_fighters_without_source_name_match": gsum["db_fighters_without_source_name_match"],
        "source_names_without_db_row": len(set(ident["urls_by_name"]) - {f["name"] for f in db["fighters"]}),
    }
    if "fighters_held" in expected:       # real-data run: B2-A found exactly one of each
        A.eq("identity: names mapping to >1 URL (Bruno Silva)", 1, len(bruno))
        A.eq("identity: URLs under >1 name (Rendon)", 1, len(rendon))
    A.eq("identity: DB fighters lacking a source name", 0, gsum["db_fighters_without_source_name_match"])

    return {
        "tool": "scripts.b2_reconcile", "ticket": "FTR-01B2-1", "mode": "READ-ONLY DRY RUN",
        "read_only_mode": db.get("read_only_mode"),
        "hashes": hashes,
        "database_counts": {"fights": len(db["fights"]), "fighters": len(db["fighters"]),
                            "predictions_log": db["predictions_log"],
                            "fights_method_non_null": method_non_null},
        "source_counts": {"bouts": len(src), "fighter_urls": ident["distinct_urls"],
                          "fighter_names": ident["distinct_names"],
                          "name_url_pairs": ident["name_url_pairs"]},
        "bout_reconciliation": bouts,
        "converted_vs_original": conv_report,
        "corner_url_completeness": urls,
        "fight_payload_summary": fsum,
        "fighter_payload_summary": gsum,
        "fighters_by_source_url": {
            "sex": sex_by_url, "sex_basis": sex_basis_by_url,
            "primary_division_set": prim_set, "primary_division_null": len(fighters) - prim_set,
            "primary_division_basis": dict(Counter(d["primary_division_basis"] for d in fighters.values())),
            "primary_division_distribution": dict(Counter(d["primary_division"] for d in fighters.values() if d["primary_division"])),
            "divisions_fought_count": dict(Counter(len(d["divisions_fought"]) for d in fighters.values())),
            "moved_divisions": moved,
            "missing_physical": per_url_missing,
            "career_block_basis": dict(Counter(d["career_block_basis"] for d in fighters.values())),
            "cross_sex": xs,
        },
        "db_vs_source_physicals": phys_cmp,
        "identity_exceptions": identity,
        "payload_hashes": ({"fights": stable_hash(fight_payload),
                            "fighters": stable_hash(fighter_payload)}
                           if A.failed == 0 else None),
        "migration_ready": A.failed == 0,
        "readiness_note": ("all reconciliation assertions passed (dry run only; no migration is "
                           "authorised by this report)" if A.failed == 0 else
                           "NOT READY: reconciliation failed; payloads and hashes withheld"),
        "assertions": A.items,
        "assertion_totals": {"pass": sum(1 for i in A.items if i["status"] == "PASS"),
                             "warn": A.warned, "fail": A.failed},
    }


def run(original_path: str, converted_path: str, conn,
        expected_hashes: Optional[Dict[str, str]] = None,
        expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """``expected_hashes`` only changes WHICH digests are pinned (test fixtures);
    a mismatch always aborts and every validation below always runs."""
    hashes = verify_hashes(original_path, converted_path, expected_hashes)
    if not hashes["all_match"]:
        raise ReconcileError("source file hash mismatch: " + json.dumps(
            {k: hashes[k]["match"] for k in ("original", "converted")}))
    try:
        db = load_db(conn)
    finally:
        conn.rollback()                      # never commit; ends the read-only txn
    original = load_source(original_path, ORIGINAL_USECOLS)
    converted = load_source(converted_path, CONVERTED_USECOLS)
    return reconcile(original, converted, db, hashes, expected)


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #

def _database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    env = os.path.join(os.path.dirname(__file__), "..", ".env")
    if os.path.exists(env):
        for line in open(env, encoding="utf-8"):
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise ReconcileError("DATABASE_URL is not set")


def render_text(rep: Dict[str, Any]) -> str:
    t = rep["assertion_totals"]
    lines = [f"{rep['ticket']} {rep['mode']}  read_only={rep['read_only_mode']}",
             f"assertions: {t['pass']} PASS / {t['warn']} WARN / {t['fail']} FAIL",
             (f"payload hashes: fights={rep['payload_hashes']['fights'][:16]}... "
              f"fighters={rep['payload_hashes']['fighters'][:16]}..." if rep["payload_hashes"]
              else "payload hashes: WITHHELD (reconciliation failed)"),
             f"migration_ready={rep['migration_ready']}"]
    for a in rep["assertions"]:
        if a["status"] != "PASS":
            lines.append(f"  {a['status']}: {a['name']} expected={a['expected']} observed={a['observed']}")
    return "\n".join(lines)


def main(argv: Optional[Iterable[str]] = None, *, engine=None,
         expected_hashes: Optional[Dict[str, str]] = None,
         expected: Optional[Dict[str, Any]] = None) -> int:
    """Keyword-only ``engine``/``expected_hashes``/``expected`` exist for tests;
    the command line never sets them (production pins and B2-A expectations apply)."""
    ap = argparse.ArgumentParser(description="FTR-01B2-1 read-only source reconciliation")
    ap.add_argument("--original", required=True)
    ap.add_argument("--converted", required=True)
    ap.add_argument("--out", help="write the full JSON report here (keep outside the repo)")
    args = ap.parse_args(list(argv) if argv is not None else None)
    try:
        from sqlalchemy import create_engine
        eng = engine
        if eng is None:
            eng = create_engine(_database_url(), pool_pre_ping=True)
            expected = B2A_EXPECTED
        with eng.connect() as conn:
            rep = run(args.original, args.converted, conn,
                      expected_hashes=expected_hashes, expected=expected)
    except ReconcileError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:                                  # noqa: BLE001
        print(f"BLOCKED: {type(exc).__name__} (details withheld to avoid leaking connection data)",
              file=sys.stderr)
        return 2
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, indent=2, sort_keys=True, default=str)
    print(render_text(rep))
    return 1 if rep["assertion_totals"]["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
