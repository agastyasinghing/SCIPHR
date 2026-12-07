"""
FTR-01B2-2 — local rehearsal harness for the additive B2 schema migration.

Runs ONLY against a throw-away database that this harness itself creates inside
a LOOPBACK PostgreSQL server named by ``SCIPHR_TEST_DATABASE_URL`` (maintenance
connection).  Databases it creates/drops must match ``sciphr_rehearsal_*`` /
``sciphr_test_*``.  It never reads ``DATABASE_URL`` or ``backend/.env`` and never
connects to Supabase or any non-loopback host (see ``scripts.b2_schema`` guards).
All data is synthetic.  The legacy schema is built with ``Base.metadata.create_all``
purely to reproduce how production was created; the migration itself never uses it.

    SCIPHR_TEST_DATABASE_URL=postgresql://postgres:@127.0.0.1:5432/postgres \
        python -m scripts.b2_schema_rehearsal
"""

from __future__ import annotations

import datetime as dt
import json
import os
import secrets
import sys
from typing import Any, Dict, List, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.models import (Base, Event, EventFight, Fight, Fighter, PredictionLog)  # noqa: E402
from scripts import b2_schema as b2s  # noqa: E402

ALL_TABLES = ["fighters", "fights", "events", "event_fights", "predictions_log",
              "odds_history", "narrative_outcomes"]


# --------------------------------------------------------------------------- #
# Disposable database lifecycle (guarded)                                     #
# --------------------------------------------------------------------------- #

def admin_engine(environ: Optional[Dict[str, str]] = None):
    env = dict(os.environ) if environ is None else environ
    url = b2s.validate_admin_url(env.get(b2s.ENV_VAR), env)      # no query params, loopback spelling, not protected
    return create_engine(url, isolation_level="AUTOCOMMIT"), url


def _guard_name(name: str) -> str:
    if not b2s.DISPOSABLE_DB_RE.match(name):
        raise b2s.TargetRefused(f"refusing to create/drop non-disposable database {name!r}")
    return name


def _preflight(admin, name: str, env: Dict[str, str]):
    """Everything that can be refused without connecting: the engine actually passed in
    (URL and connect path) and the name of the database about to be created/dropped."""
    _guard_name(name)
    url = b2s.guard_admin_engine(admin, env)
    b2s.validate_target_url(url.set(database=name).render_as_string(hide_password=False), env)
    return url


def _verify_admin(conn, url, name: str, env: Dict[str, str]) -> None:
    """Authorises CREATE/DROP on THIS connection only; the caller must mutate on it."""
    ident = b2s.verify_bound_connection(conn, url, env, require_disposable_db=False)
    b2s.refuse_if_protected(ident["server_port"] or url.port or 5432, name, env)


def create_disposable_db(admin, admin_url, prefix: str = "sciphr_rehearsal",
                         environ: Optional[Dict[str, str]] = None) -> Any:
    env = dict(os.environ) if environ is None else environ
    name = _guard_name(f"{prefix}_{secrets.token_hex(4)}")
    url = _preflight(admin, name, env)
    with admin.connect() as c:                       # ONE connection: verify, then create
        _verify_admin(c, url, name, env)
        c.execute(text(f'CREATE DATABASE "{name}"'))
    return name, admin.url.set(database=name)


def drop_disposable_db(admin, name: str, environ: Optional[Dict[str, str]] = None) -> None:
    env = dict(os.environ) if environ is None else environ
    url = _preflight(admin, name, env)
    with admin.connect() as c:                       # ONE connection: verify, then terminate and drop
        _verify_admin(c, url, name, env)
        c.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                       "WHERE datname = :n AND pid <> pg_backend_pid()"), {"n": name})
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))


# --------------------------------------------------------------------------- #
# Legacy schema + synthetic fixtures                                          #
# --------------------------------------------------------------------------- #

def build_legacy_schema(engine, environ: Optional[Dict[str, str]] = None) -> None:
    url = b2s.guard_engine(engine, environ)
    with engine.begin() as c:
        b2s.verify_bound_connection(c, url, environ)
        Base.metadata.create_all(c)          # reproduces how production was built; NOT the migration


FEATURES = {"r_fighter_SlpM": 4.25, "r_knockdowns": 0.0, "r_ctrl_time_sec": 121.0, "nested": [1, 2, 3]}


def _fighter(name, **kw):
    base = dict(name=name, wins=10, losses=2, draws=0, age=30.0, height_cm=180.0, reach_cm=185.0,
                weight_lbs=155.0, weight_class="Lightweight", slpm=4.1, str_acc=0.48, str_def=0.55,
                td_avg=1.2, td_acc=0.4, td_def=0.7, sub_avg=0.3, is_active=True,
                last_fight_date=dt.date(2024, 5, 1), latest_features=dict(FEATURES), was_red=True,
                last_fight_opp="Opp", aura_score=61.5, composite_score=70.25)
    base.update(kw)
    return Fighter(**base)


def seed_synthetic(engine, environ: Optional[Dict[str, str]] = None) -> Dict[str, int]:
    url = b2s.guard_engine(engine, environ)
    with engine.begin() as conn, Session(bind=conn) as s:
        b2s.verify_bound_connection(conn, url, environ)      # the seed is written on this connection
        s.add_all([
            _fighter("Alpha One"), _fighter("Bravo Two", weight_class="Welterweight"),
            _fighter("Bruno Silva", weight_class="Flyweight", wins=14, losses=5, draws=2),
            _fighter("Montserrat Rendon", weight_class="Strawweight"),
            _fighter("Montse Rendon", weight_class="Strawweight"),
            _fighter("Aaron Pico", weight_class="Featherweight", height_cm=0.0, reach_cm=0.0, age=28.0,
                     slpm=0.0, str_acc=0.0, str_def=0.0, td_avg=0.0, td_acc=0.0, td_def=0.0, sub_avg=0.0),
            _fighter("Charlie Three", latest_features=None, aura_score=None, composite_score=None),
        ])
        fights = [
            ("Alpha One", "Bravo Two", dt.date(2020, 1, 1), "Alpha One", None, "Lightweight"),
            ("Bruno Silva", "Alpha One", dt.date(2021, 1, 1), "Bruno Silva", None, "Flyweight"),
            ("Bruno Silva", "Bravo Two", dt.date(2022, 1, 1), "Bravo Two", None, "Middleweight"),
            ("Montserrat Rendon", "Charlie Three", dt.date(2023, 9, 23), "Montserrat Rendon", None, "Strawweight"),
            ("Montse Rendon", "Charlie Three", dt.date(2025, 9, 13), "No Contest", None, "Strawweight"),
            ("Aaron Pico", "Alpha One", dt.date(2025, 8, 16), "Alpha One", None, "Featherweight"),
            ("Charlie Three", "Bravo Two", dt.date(2019, 3, 1), None, None, "0"),
            ("Alpha One", "Charlie Three", dt.date(2018, 2, 1), "Alpha One", None, "Catch Weight"),
        ]
        s.add_all([Fight(r_name=r, b_name=b, date=d, winner=w, method=m, weight_class=wc)
                   for r, b, d, w, m, wc in fights])
        ev = Event(event_name="Synthetic Card", event_date=dt.date(2026, 1, 1), is_published=False)
        s.add(ev)
        s.flush()
        s.add(EventFight(event_id=ev.id, fighter1_name="Alpha One", fighter2_name="Bravo Two",
                         narratives=["HYPE_TRAIN"]))
        s.add(PredictionLog(fighter1="Alpha One", fighter2="Bravo Two", winner="Alpha One",
                            confidence=0.7, prob_f1=0.7, prob_f2=0.3))
        s.commit()
    with engine.connect() as c:
        return {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in ALL_TABLES}


# --------------------------------------------------------------------------- #
# Snapshots (SELECT only)                                                     #
# --------------------------------------------------------------------------- #

_COL_DEF = text(
    "SELECT c.column_name, c.ordinal_position, c.data_type, c.udt_name, c.is_nullable, c.column_default, "
    "c.character_maximum_length, c.numeric_precision, c.numeric_scale, a.attnum "
    "FROM information_schema.columns c JOIN pg_attribute a "
    "ON a.attrelid = ('public.' || c.table_name)::regclass AND a.attname = c.column_name "
    "WHERE c.table_schema = 'public' AND c.table_name = :t ORDER BY c.ordinal_position")
_IDX = text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='public' AND tablename=:t ORDER BY 1")
_CON = text("SELECT conname, contype::text, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = ('public.' || :t)::regclass ORDER BY 1")


def snapshot(conn, tables: List[str] = ALL_TABLES) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for t in tables:
        cols = [list(r) for r in conn.execute(_COL_DEF, {"t": t}).all()]
        out[t] = {
            "columns": cols,
            "indexes": {r[0]: r[1] for r in conn.execute(_IDX, {"t": t}).all()},
            "constraints": {r[0]: [r[1], r[2]] for r in conn.execute(_CON, {"t": t}).all()},
            "rowcount": conn.execute(text(f"SELECT COUNT(*) FROM public.{t}")).scalar(),
        }
    return out


def legacy_columns(snap_table: Dict[str, Any], new_names) -> List[str]:
    return [c[0] for c in snap_table["columns"] if c[0] not in new_names]


def row_checksums(conn, table: str, cols: List[str]) -> Dict[str, Any]:
    """Per-row md5 over LEGACY columns only, plus xmin/ctid (a rewrite would change them)."""
    rowexpr = ", ".join(f'"{c}"' for c in cols)
    rows = conn.execute(text(
        f'SELECT id, md5(ROW({rowexpr})::text), xmin::text, ctid::text FROM public.{table} ORDER BY id')).all()
    per_row = {str(r[0]): r[1] for r in rows}
    import hashlib
    digest = hashlib.sha256(json.dumps(sorted(per_row.items())).encode()).hexdigest()
    return {"per_row": per_row, "table_digest": digest,
            "physical": {str(r[0]): [r[2], r[3]] for r in rows}}


def full_checksums(conn, snap: Dict[str, Any], new_by_table: Dict[str, List[str]]) -> Dict[str, Any]:
    return {t: row_checksums(conn, t, legacy_columns(snap[t], set(new_by_table.get(t, []))))
            for t in snap}


def normalize_positions(snap: Dict[str, Any]) -> Dict[str, Any]:
    """Replace ordinal_position/attnum by rank.  PostgreSQL never reuses a dropped column's
    attnum, so re-adding the B2 columns after a rollback gives them higher physical numbers
    while the logical schema (names, types, order, defaults, indexes) is identical."""
    out = {}
    for t, v in snap.items():
        cols = sorted(v["columns"], key=lambda c: c[1])
        out[t] = dict(v, columns=[[c[0], i + 1, *c[2:9], i + 1] for i, c in enumerate(cols)])
    return out


def diff_snapshots(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    d: Dict[str, Any] = {}
    for t in before:
        b, a = before[t], after[t]
        bc, ac = {c[0]: c for c in b["columns"]}, {c[0]: c for c in a["columns"]}
        d[t] = {
            "columns_added": sorted(set(ac) - set(bc)),
            "columns_removed": sorted(set(bc) - set(ac)),
            "columns_changed": sorted(n for n in set(bc) & set(ac) if bc[n] != ac[n]),
            "indexes_added": sorted(set(a["indexes"]) - set(b["indexes"])),
            "indexes_removed": sorted(set(b["indexes"]) - set(a["indexes"])),
            "indexes_changed": sorted(n for n in set(b["indexes"]) & set(a["indexes"]) if b["indexes"][n] != a["indexes"][n]),
            "constraints_added": sorted(set(a["constraints"]) - set(b["constraints"])),
            "constraints_removed": sorted(set(b["constraints"]) - set(a["constraints"])),
            "constraints_changed": sorted(n for n in set(b["constraints"]) & set(a["constraints"])
                                          if b["constraints"][n] != a["constraints"][n]),
            "rowcount_changed": b["rowcount"] != a["rowcount"],
        }
    return d


# --------------------------------------------------------------------------- #
# Behavioural checks on the migrated schema (always rolled back)              #
# --------------------------------------------------------------------------- #

def behaviour_checks(engine, environ: Optional[Dict[str, str]] = None) -> Dict[str, bool]:
    res: Dict[str, bool] = {}
    url = b2s.guard_engine(engine, environ)
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            b2s.verify_bound_connection(conn, url, environ)
            conn.execute(text("UPDATE fights SET source_fight_url = NULL"))
            res["null_urls_accepted_many_rows"] = True          # all rows NULL = many NULLs under UNIQUE
            conn.execute(text("UPDATE fights SET source_fight_url = 'http://ufcstats.com/fight-details/aaaaaaaaaaaaaaaa' WHERE id = (SELECT min(id) FROM fights)"))
            sp = conn.begin_nested()
            try:
                conn.execute(text("UPDATE fights SET source_fight_url = 'http://ufcstats.com/fight-details/aaaaaaaaaaaaaaaa' WHERE id = (SELECT max(id) FROM fights)"))
                res["duplicate_fight_url_rejected"] = False
            except IntegrityError:
                res["duplicate_fight_url_rejected"] = True
            finally:
                sp.rollback()
            u = "http://ufcstats.com/fighter-details/0123456789abcdef"
            conn.execute(text("UPDATE fighters SET source_fighter_url = :u WHERE name IN ('Montserrat Rendon','Montse Rendon')"), {"u": u})
            res["rendon_two_rows_share_fighter_url"] = conn.execute(
                text("SELECT COUNT(*) FROM fighters WHERE source_fighter_url = :u"), {"u": u}).scalar() == 2
            conn.execute(text("UPDATE fighters SET divisions_fought = CAST(:j AS jsonb), sex = 'F', identity_flag = NULL WHERE name = 'Montse Rendon'"),
                         {"j": json.dumps(["Women's Strawweight"])})
            res["jsonb_and_char1_roundtrip"] = conn.execute(text(
                "SELECT divisions_fought->>0 = 'Women''s Strawweight' AND sex = 'F' FROM fighters WHERE name='Montse Rendon'")).scalar() is True
            sp = conn.begin_nested()
            try:
                conn.execute(text("UPDATE fighters SET sex = 'FF' WHERE name = 'Montse Rendon'"))
                res["char1_rejects_two_chars"] = False
            except Exception:                                    # noqa: BLE001
                res["char1_rejects_two_chars"] = True
            finally:
                sp.rollback()
        finally:
            tx.rollback()                                        # nothing from these checks persists
    return res


# --------------------------------------------------------------------------- #
# Full rehearsal A-I                                                          #
# --------------------------------------------------------------------------- #

def run_rehearsal(environ: Optional[Dict[str, str]] = None, keep: bool = False) -> Dict[str, Any]:
    admin, admin_url = admin_engine(environ)
    name, url = create_disposable_db(admin, admin_url, environ=environ)
    engine = None
    rep: Dict[str, Any] = {"database": name, "steps": {}}
    try:
        b2s.validate_target_url(str(url.render_as_string(hide_password=False)), dict(environ or os.environ))
        engine = create_engine(url)
        m = b2s.load_manifest()
        new_by_table = {t: [c["name"] for c in cols] for t, cols in m["new_columns"].items()}
        build_legacy_schema(engine, environ)                                          # A
        counts = seed_synthetic(engine, environ)                                      # B
        with engine.connect() as c:                                                   # C
            ident = b2s.verify_connected_target(c)
            snap0 = snapshot(c)
            sums0 = full_checksums(c, snap0, {})
            c.rollback()
        rep["steps"]["A_B_C"] = {"server": ident, "row_counts": counts,
                                 "table_digests": {t: sums0[t]["table_digest"] for t in sums0}}
        rep["steps"]["D_forward"] = b2s.apply_forward(engine, environ=environ)        # D
        with engine.connect() as c:
            rep["steps"]["D_forward_state"] = b2s.inspect_state(c)
            c.rollback()
        with engine.connect() as c:                                                   # E
            snap1 = snapshot(c)
            sums1 = full_checksums(c, snap1, new_by_table)
            c.rollback()
        d01 = diff_snapshots(snap0, snap1)
        added_cols = {t: d01[t]["columns_added"] for t in ("fights", "fighters")}
        new_nullable = all(col[4] == "YES" for t in new_by_table for col in snap1[t]["columns"]
                           if col[0] in new_by_table[t])
        legacy_unchanged = all(not d01[t]["columns_changed"] and not d01[t]["columns_removed"] for t in d01)
        rep["steps"]["E_verify"] = {
            "columns_added_exact": {t: sorted(added_cols[t]) == sorted(new_by_table[t]) for t in added_cols},
            "indexes_added": {t: d01[t]["indexes_added"] for t in ("fights", "fighters")},
            "no_indexes_or_constraints_removed_or_changed": all(
                not d01[t][k] for t in d01 for k in ("indexes_removed", "indexes_changed",
                                                       "constraints_removed", "constraints_changed")),
            "constraints_added": {t: d01[t]["constraints_added"] for t in d01},
            "all_new_columns_nullable": new_nullable,
            "legacy_column_definitions_unchanged": legacy_unchanged,
            "row_counts_unchanged": all(not d01[t]["rowcount_changed"] for t in d01),
            "legacy_row_checksums_identical": all(sums0[t]["per_row"] == sums1[t]["per_row"] for t in sums0),
            "no_row_rewritten_xmin_ctid_identical": all(sums0[t]["physical"] == sums1[t]["physical"] for t in sums0),
            "untouched_tables_identical": all(snap0[t] == snap1[t] for t in m["protected_untouched_tables"]),
            "b2_dependents_are_exactly_the_manifest_indexes": rep["steps"]["D_forward_state"]["owned_dependents"] == sorted(
                f"{i['table']}.{i['columns'][0]}->index {i['name']}" for i in m["new_indexes"]),
            "behaviour": behaviour_checks(engine, environ),
        }
        rep["steps"]["G_rollback"] = b2s.apply_rollback(engine, environ=environ)      # G
        with engine.connect() as c:                                                   # H
            snap2 = snapshot(c)
            sums2 = full_checksums(c, snap2, {})
            c.rollback()
        rep["steps"]["H_verify"] = {
            "schema_identical_to_baseline": snap2 == snap0,
            "legacy_row_checksums_identical": all(sums0[t]["per_row"] == sums2[t]["per_row"] for t in sums0),
            "no_row_rewritten_xmin_ctid_identical": all(sums0[t]["physical"] == sums2[t]["physical"] for t in sums0),
            "table_digests_identical": {t: sums0[t]["table_digest"] == sums2[t]["table_digest"] for t in sums0},
        }
        rep["steps"]["I_reapply"] = b2s.apply_forward(engine, environ=environ)                         # I
        with engine.connect() as c:
            snap3 = snapshot(c)
            c.rollback()
        rep["steps"]["I_verify"] = {
            "logical_schema_identical_to_first_apply": normalize_positions(snap3) == normalize_positions(snap1),
            "indexes_and_constraints_identical_to_first_apply": all(
                snap3[t]["indexes"] == snap1[t]["indexes"] and snap3[t]["constraints"] == snap1[t]["constraints"]
                for t in snap1),
        }
        # informational (not a failure): physical attnums of re-added columns are higher
        rep["info_attnum_shift_after_reapply"] = snap3 != snap1
        rep["snapshot_baseline"] = snap0
        rep["snapshot_after_forward"] = snap1
        rep["table_digests"] = {t: sums0[t]["table_digest"] for t in sums0}
        rep["passed"] = _all_true(rep)
        return rep
    finally:
        if engine is not None:
            engine.dispose()
        if not keep:
            drop_disposable_db(admin, name, environ=environ)
        admin.dispose()


def _all_true(rep: Dict[str, Any]) -> bool:
    """Every boolean verification in steps E/H/I is True and the state transitions are right."""
    st = rep["steps"]
    checks: List[Any] = [st["D_forward"]["before"] == "LEGACY", st["D_forward"]["after"] == "APPLIED",
                         st["G_rollback"]["before"] == "APPLIED", st["G_rollback"]["after"] == "LEGACY",
                         st["I_reapply"]["after"] == "APPLIED"]
    for step in ("E_verify", "H_verify", "I_verify"):
        for k, v in st[step].items():
            if k in ("indexes_added", "constraints_added", "D_forward_state"):
                continue
            checks += list(v.values()) if isinstance(v, dict) else [v]
    return all(c is True for c in checks)


def main() -> int:
    try:
        rep = run_rehearsal()
    except b2s.MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    slim = {k: v for k, v in rep.items() if not k.startswith("snapshot")}
    print(json.dumps(slim, indent=2, default=str))
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
