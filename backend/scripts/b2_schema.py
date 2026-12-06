"""
FTR-01B2-2 — standalone runner for the additive B2 schema migration.

LOCAL / DISPOSABLE DATABASES ONLY.  This runner refuses (``TargetRefused``) any
target that is not an explicitly selected, loopback-hosted PostgreSQL database
named ``sciphr_test_*`` / ``sciphr_rehearsal_*``.  It reads the target from
``SCIPHR_TEST_DATABASE_URL`` only: it never reads ``DATABASE_URL`` or
``backend/.env`` and refuses a target equal to ``DATABASE_URL``.  Applying the
migration to any other database (e.g. Supabase) is deliberately NOT possible
from this tool; that needs a separate, explicitly approved production gate.

It uses no migration framework: the existing database has no Alembic version
table and was built with ``Base.metadata.create_all``.  State is derived from
the live catalog, so no marker table (a new object) is needed:

    LEGACY        none of the B2 columns/indexes exist; legacy schema matches
    APPLIED       all 28 columns and both indexes exist exactly as specified
    PARTIAL       some B2 objects exist
    INCONSISTENT  wrong legacy schema, missing table, type/index conflict, ...

``up`` runs only from LEGACY, ``down`` only from APPLIED.  Both execute the
explicit SQL file in ONE transaction (PostgreSQL DDL is transactional) under an
ACCESS EXCLUSIVE lock, verify the resulting state inside the transaction and
commit only if verification passes.

    SCIPHR_TEST_DATABASE_URL=postgresql://.../sciphr_test_x \
        python -m scripts.b2_schema status|up|down [--allow-data-loss]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

MIGRATION_DIR = os.path.join(os.path.dirname(__file__), "..", "db", "b2_migration")
ENV_VAR = "SCIPHR_TEST_DATABASE_URL"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DISPOSABLE_DB_RE = re.compile(r"^sciphr_(test|rehearsal)_[a-z0-9_]{1,40}$")
FORBIDDEN_SUBSTRINGS = ("supabase", "pooler", "amazonaws", "neon.tech", "render.com",
                        "railway", "azure", "googleapis", "cockroach")


class MigrationError(RuntimeError):
    """Preflight/verification failure: nothing was (or stays) changed."""


class TargetRefused(MigrationError):
    """The requested database is not an approved disposable local target."""


# --------------------------------------------------------------------------- #
# Manifest                                                                    #
# --------------------------------------------------------------------------- #

def _read(path: str) -> str:
    with open(os.path.join(MIGRATION_DIR, path), "rb") as fh:
        return fh.read().replace(b"\r\n", b"\n").decode("utf-8")


def load_manifest() -> Dict[str, Any]:
    with open(os.path.join(MIGRATION_DIR, "manifest.json"), encoding="utf-8") as fh:
        return json.load(fh)


def load_sql(direction: str, manifest: Optional[Dict[str, Any]] = None) -> str:
    """Return the SQL text after verifying it against the manifest hash."""
    m = manifest or load_manifest()
    entry = m["files"][direction]
    sql = _read(entry["path"])
    if hashlib.sha256(sql.encode("utf-8")).hexdigest() != entry["sha256_lf"]:
        raise MigrationError(f"{entry['path']} does not match manifest hash; refusing to run")
    return sql


# --------------------------------------------------------------------------- #
# Target guards                                                               #
# --------------------------------------------------------------------------- #

def _check_common(url_text: Optional[str], environ: Dict[str, str]) -> URL:
    if not url_text or not url_text.strip():
        raise TargetRefused(f"no target database specified (set {ENV_VAR})")
    low = url_text.lower()
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in low:
            raise TargetRefused(f"target looks like a hosted/production database ({bad!r}); refused")
    try:
        u = make_url(url_text)
    except Exception as exc:                                  # noqa: BLE001
        raise TargetRefused(f"unparseable database URL ({type(exc).__name__})") from None
    if not u.drivername.startswith("postgresql"):
        raise TargetRefused(f"only PostgreSQL targets are allowed, got {u.drivername!r}")
    if (u.host or "") not in LOOPBACK_HOSTS:
        raise TargetRefused("target host is not loopback (127.0.0.1/localhost/::1); refused")
    prod = environ.get("DATABASE_URL")
    if prod:
        try:
            p = make_url(prod)
            if (p.host, p.port, p.database) == (u.host, u.port, u.database):
                raise TargetRefused("target equals DATABASE_URL; refused")
        except TargetRefused:
            raise
        except Exception:                                      # noqa: BLE001
            pass
    return u


def validate_target_url(url_text: Optional[str], environ: Optional[Dict[str, str]] = None) -> URL:
    """Strict gate for running the migration: loopback + disposable database name."""
    u = _check_common(url_text, dict(os.environ) if environ is None else environ)
    if not u.database or not DISPOSABLE_DB_RE.match(u.database):
        raise TargetRefused("database name must match sciphr_test_* / sciphr_rehearsal_*; refused")
    return u


def validate_admin_url(url_text: Optional[str], environ: Optional[Dict[str, str]] = None) -> URL:
    """Gate for the rehearsal harness's server connection (used only to CREATE/DROP
    disposable databases): loopback PostgreSQL, any maintenance database name."""
    return _check_common(url_text, dict(os.environ) if environ is None else environ)


def target_from_env(environ: Optional[Dict[str, str]] = None) -> URL:
    env = dict(os.environ) if environ is None else environ
    return validate_target_url(env.get(ENV_VAR), env)


def verify_connected_target(conn) -> Dict[str, Any]:
    """Second line of defence: ask the server who it is before doing anything."""
    row = conn.execute(text("SELECT current_database(), inet_server_addr()::text, "
                            "current_setting('server_version')")).one()
    db, addr, ver = row
    if not DISPOSABLE_DB_RE.match(db or ""):
        raise TargetRefused(f"connected database {db!r} is not a disposable test database")
    if addr is not None and addr.split("/")[0] not in LOOPBACK_HOSTS:
        raise TargetRefused("server address is not loopback; refused")
    return {"database": db, "server_addr": addr, "server_version": ver}


# --------------------------------------------------------------------------- #
# Catalog inspection (SELECT only)                                            #
# --------------------------------------------------------------------------- #

_COLS_SQL = text(
    "SELECT column_name, data_type, is_nullable, character_maximum_length "
    "FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t "
    "ORDER BY ordinal_position")
_REL_SQL = text(
    "SELECT c.relname, c.relkind, i.indexdef FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
    "LEFT JOIN pg_indexes i ON i.schemaname = 'public' AND i.indexname = c.relname "
    "WHERE c.relname = ANY(:names)")


def inspect_state(conn, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    m = manifest or load_manifest()
    issues: List[str] = []
    present: Dict[str, List[str]] = {}
    for table in m["touched_tables"]:
        rows = conn.execute(_COLS_SQL, {"t": table}).all()
        if not rows:
            issues.append(f"MISSING_TABLE:{table}")
            present[table] = []
            continue
        actual = {r[0]: r for r in rows}
        new_specs = {c["name"]: c for c in m["new_columns"][table]}
        present[table] = [n for n in actual if n in new_specs]
        for name in present[table]:
            _, dt, nullable, ml = actual[name]
            spec = new_specs[name]
            if dt != spec["data_type"] or nullable != "YES" or (spec["char_max_length"] or None) != (ml or None):
                issues.append(f"COLUMN_CONFLICT:{table}.{name}:{dt}/{nullable}/{ml}")
        legacy = {c["name"]: c for c in m["legacy_expected"][table]}
        legacy_actual = {n: r for n, r in actual.items() if n not in new_specs}
        for n in sorted(set(legacy) - set(legacy_actual)):
            issues.append(f"LEGACY_COLUMN_MISSING:{table}.{n}")
        for n in sorted(set(legacy_actual) - set(legacy)):
            issues.append(f"LEGACY_UNKNOWN_COLUMN:{table}.{n}")
        for n, spec in legacy.items():
            r = legacy_actual.get(n)
            if r is None:
                continue
            allowed = spec.get("data_type_any") or [spec["data_type"]]
            if r[1] not in allowed or r[2] != spec["nullable"]:
                issues.append(f"LEGACY_COLUMN_CHANGED:{table}.{n}:{r[1]}/{r[2]}")
    idx_found: Dict[str, str] = {}
    names = [i["name"] for i in m["new_indexes"]]
    for relname, relkind, indexdef in conn.execute(_REL_SQL, {"names": names}).all():
        if relkind != "i":
            issues.append(f"INDEX_NAME_TAKEN_BY_NON_INDEX:{relname}:{relkind}")
        else:
            idx_found[relname] = indexdef
    for spec in m["new_indexes"]:
        got = idx_found.get(spec["name"])
        if got is not None and got != spec["indexdef"]:
            issues.append(f"INDEX_CONFLICT:{spec['name']}")
    total_new = sum(len(v) for v in m["new_columns"].values())
    n_cols = sum(len(v) for v in present.values())
    n_idx = len(idx_found)
    if issues:
        status = "INCONSISTENT"
    elif n_cols == 0 and n_idx == 0:
        status = "LEGACY"
    elif n_cols == total_new and n_idx == len(m["new_indexes"]):
        status = "APPLIED"
    else:
        status = "PARTIAL"
    return {"status": status, "issues": issues, "new_columns_present": n_cols,
            "new_columns_expected": total_new, "new_indexes_present": sorted(idx_found),
            "present_by_table": present}


_B2_DATA_SQL = "SELECT COUNT(*) FROM public.{t} WHERE {cond}"


def b2_data_rows(conn, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """Rows holding any non-NULL B2 value (rollback would destroy them)."""
    m = manifest or load_manifest()
    out = {}
    for table, cols in m["new_columns"].items():
        cond = " OR ".join(f'"{c["name"]}" IS NOT NULL' for c in cols)
        out[table] = conn.execute(text(_B2_DATA_SQL.format(t=table, cond=cond))).scalar()
    return out


# --------------------------------------------------------------------------- #
# Apply                                                                       #
# --------------------------------------------------------------------------- #

def _run(engine, direction: str, *, allow_data_loss: bool = False) -> Dict[str, Any]:
    m = load_manifest()
    sql = load_sql(direction, m)                                  # hash-pinned
    want_before, want_after = (("LEGACY", "APPLIED") if direction == "up" else ("APPLIED", "LEGACY"))
    with engine.connect() as conn:
        with conn.begin():                                        # one transaction; rollback on any error
            ident = verify_connected_target(conn)
            def _require(st):
                if st["status"] != want_before:
                    raise MigrationError(
                        f"cannot run {direction}: state is {st['status']} (need {want_before}); "
                        f"issues={st['issues']}; nothing changed")
            _require(inspect_state(conn, m))                      # clear refusal first (e.g. missing table)
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text("LOCK TABLE public.fighters, public.fights IN ACCESS EXCLUSIVE MODE"))
            before = inspect_state(conn, m)                       # re-check under the lock (no TOCTOU)
            _require(before)
            if direction == "down" and not allow_data_loss:
                held = b2_data_rows(conn, m)
                if any(held.values()):
                    raise MigrationError(f"rollback would delete B2 data {held}; pass --allow-data-loss "
                                         "only after taking a backup; nothing changed")
            conn.exec_driver_sql(sql)
            after = inspect_state(conn, m)
            if after["status"] != want_after or after["issues"]:
                raise MigrationError(f"post-{direction} verification failed: {after['status']} "
                                     f"{after['issues']}; transaction rolled back")
    return {"direction": direction, "target": ident, "before": before["status"], "after": after["status"],
            "migration": m["migration_id"], "version": m["version"]}


def apply_forward(engine) -> Dict[str, Any]:
    return _run(engine, "up")


def apply_rollback(engine, *, allow_data_loss: bool = False) -> Dict[str, Any]:
    return _run(engine, "down", allow_data_loss=allow_data_loss)


def status(engine) -> Dict[str, Any]:
    with engine.connect() as conn:
        ident = verify_connected_target(conn)
        st = inspect_state(conn)
        conn.rollback()
    return {"target": ident, **st}


def main(argv: Optional[List[str]] = None, environ: Optional[Dict[str, str]] = None) -> int:
    ap = argparse.ArgumentParser(description="FTR-01B2-2 additive schema migration (local disposable DB only)")
    ap.add_argument("action", choices=["status", "up", "down"])
    ap.add_argument("--allow-data-loss", action="store_true", help="permit rollback to drop non-NULL B2 data")
    args = ap.parse_args(argv)
    try:
        url = target_from_env(environ)
        engine = create_engine(url)
        if args.action == "status":
            out = status(engine)
        elif args.action == "up":
            out = apply_forward(engine)
        else:
            out = apply_rollback(engine, allow_data_loss=args.allow_data_loss)
        print(json.dumps(out, indent=2, default=str))
        return 0
    except MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:                                       # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)      # no connection details
        return 2


if __name__ == "__main__":
    sys.exit(main())
