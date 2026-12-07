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
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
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
#
# Design.  A URL that says "localhost" proves nothing: it can be a port-forward or
# SSH tunnel to a production server, a libpq query parameter (host=, hostaddr=,
# service=, ...) can reroute it, and the environment (PGHOSTADDR, PGSERVICE, ...)
# can override it.  So the safety decision is split in three:
#   1. URL hygiene   - no query parameters at all, loopback spelling, disposable
#                      database name, not equal (under host/port normalisation)
#                      to any protected URL.
#   2. Effective     - after connecting, ask the SERVER which database it is and
#      identity        which address accepted us; both must be disposable/loopback.
#   3. Locality      - prove the server shares THIS machine's filesystem: write a
#      proof           random nonce file into a private local temp directory and
#                      make the server read it back with pg_read_file().  A remote
#                      server behind a tunnel cannot read the file, so it is refused.
# Every mutation entry point (apply_forward, apply_rollback, _run, and the
# harness's CREATE/DROP DATABASE) runs 1-3 itself; none relies on its caller.
#
# A check is only worth anything for the connection it ran on, and a URL is only
# worth anything if it is what the Engine actually connects with.  So (R2):
#   - an Engine whose connect path is overridden (connect_args, creator, custom
#     pool, do_connect hook) is refused before it connects;
#   - 2 and 3 run on the SAME connection that then performs the mutation, and bind
#     that connection (libpq parameters, current_database(), server port) to the
#     validated URL and to the protected targets.

PROTECTED_ENV_VARS = ("DATABASE_URL", "SCIPHR_PROTECTED_DATABASE_URL")
LOOPBACK_ADDRS = frozenset({"127.0.0.1", "::1"})


def _host_class(host: Optional[str]) -> str:
    """Collapse every spelling of the local machine to one identity."""
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return "loopback"
    try:
        return "loopback" if ipaddress.ip_address(h).is_loopback else h
    except ValueError:
        return h


def _identity(u: URL):
    return (_host_class(u.host), u.port or 5432, u.database)


def _check_common(url_text: Optional[str], environ: Dict[str, str]) -> URL:
    if not url_text or not str(url_text).strip():
        raise TargetRefused(f"no target database specified (set {ENV_VAR})")
    low = str(url_text).lower()
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in low:
            raise TargetRefused(f"target looks like a hosted/production database ({bad!r}); refused")
    try:
        u = make_url(str(url_text))
    except Exception as exc:                                  # noqa: BLE001
        raise TargetRefused(f"unparseable database URL ({type(exc).__name__})") from None
    if not u.drivername.startswith("postgresql"):
        raise TargetRefused(f"only PostgreSQL targets are allowed, got {u.drivername!r}")
    if u.query or "?" in str(url_text):
        raise TargetRefused("URL query parameters are not allowed (libpq host/hostaddr/service/options "
                            "overrides can re-route the connection); refused")
    if (u.host or "") not in LOOPBACK_HOSTS or "," in (u.host or ""):
        raise TargetRefused("target host is not loopback (127.0.0.1/localhost/::1); refused")
    _, port, database = _identity(u)
    refuse_if_protected(port, database, environ)
    return u


def refuse_if_protected(port: int, database: Optional[str], environ: Dict[str, str]) -> None:
    """Refuse a loopback (port, database) that is the same as any protected URL."""
    for var in PROTECTED_ENV_VARS:
        prot = environ.get(var)
        if not prot:
            continue
        try:
            p = make_url(prot)
        except Exception:                                      # noqa: BLE001
            raise TargetRefused(f"{var} is set but unparseable; cannot prove the target differs; refused") from None
        if p.drivername.startswith("postgres") and (_host_class(p.host), p.port or 5432) == ("loopback", port) \
                and (p.database == database or not p.database or not database):
            raise TargetRefused(f"target is the same database as {var} (host spelling is irrelevant); refused")


def validate_target_url(url_text, environ: Optional[Dict[str, str]] = None) -> URL:
    """Strict gate for running the migration: loopback + disposable database name."""
    u = _check_common(url_text, dict(os.environ) if environ is None else environ)
    if not u.database or not DISPOSABLE_DB_RE.match(u.database):
        raise TargetRefused("database name must match sciphr_test_* / sciphr_rehearsal_*; refused")
    return u


def validate_admin_url(url_text, environ: Optional[Dict[str, str]] = None) -> URL:
    """Gate for the rehearsal harness's server connection (used only to CREATE/DROP
    disposable databases): loopback PostgreSQL, any maintenance database name."""
    return _check_common(url_text, dict(os.environ) if environ is None else environ)


def target_from_env(environ: Optional[Dict[str, str]] = None) -> URL:
    env = dict(os.environ) if environ is None else environ
    return validate_target_url(env.get(ENV_VAR), env)


def verify_connect_path(engine) -> None:
    """Refuse an Engine that would not connect with exactly what its URL says.

    Reads SQLAlchemy internals (the default creator's closure), so anything unexpected,
    including a future SQLAlchemy layout change, fails closed.  Never opens a connection.
    """
    try:
        creator = engine.pool._creator
        cells = {n: c.cell_contents for n, c in zip(creator.__code__.co_freevars, creator.__closure__)}
        cargs, cparams = engine.dialect.create_connect_args(engine.url)
        plain = (creator.__module__ == "sqlalchemy.engine.create"
                 and len(engine.dialect.dispatch.do_connect) == 0
                 and list(cells["cargs"]) == list(cargs) and cells["cparams"] == cparams)
    except Exception:                                          # noqa: BLE001
        plain = False
    if not plain:
        raise TargetRefused("engine overrides how it connects (connect_args, creator, pool or do_connect "
                            "hook); the validated URL would not describe the connection; refused")


def guard_engine(engine, environ: Optional[Dict[str, str]] = None) -> URL:
    """Pre-connection gate applied to any Engine handed to a mutation entry point."""
    u = validate_target_url(engine.url.render_as_string(hide_password=False), environ)
    verify_connect_path(engine)
    return u


def guard_admin_engine(engine, environ: Optional[Dict[str, str]] = None) -> URL:
    """Same, for the maintenance connection used to CREATE/DROP disposable databases."""
    u = validate_admin_url(engine.url.render_as_string(hide_password=False), environ)
    if not u.database:
        raise TargetRefused("the maintenance URL must name its database explicitly; refused")
    verify_connect_path(engine)
    return u


def server_identity(conn) -> Dict[str, Any]:
    row = conn.execute(text("SELECT current_database(), inet_server_addr()::text, inet_server_port(), "
                            "current_setting('server_version')")).one()
    db, addr, port, ver = row
    return {"database": db, "server_addr": addr, "server_port": port, "server_version": ver}


def _addr_is_loopback(addr: Optional[str]) -> bool:
    if addr is None:                       # Unix-domain socket: necessarily local
        return True
    return addr.split("/")[0] in LOOPBACK_ADDRS


# Hook (tests only): maps a local path to the path the server should read.  Identity by default.
_server_path_for_proof = lambda p: p        # noqa: E731


def prove_local_server(conn) -> None:
    """Fail closed unless the server can read a random nonce file that exists only on THIS machine."""
    d = tempfile.mkdtemp(prefix="sciphr_b2_nonce_")
    nonce = secrets.token_hex(16)
    path = os.path.join(d, "nonce.txt")
    try:
        with open(path, "w", encoding="ascii") as fh:
            fh.write(nonce)
        server_path = _server_path_for_proof(path).replace("\\", "/")
        try:
            got = conn.execute(text("SELECT pg_read_file(:p)"), {"p": server_path}).scalar()
        except Exception:                                      # noqa: BLE001
            raise TargetRefused("cannot prove the database server runs on this machine (local nonce file "
                                "not readable by the server, or insufficient privilege); refused") from None
        if got != nonce:
            raise TargetRefused("server returned different content for the local nonce file; refused")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def verify_effective_server(conn, *, require_disposable_db: bool = True) -> Dict[str, Any]:
    """Inspect the ACTUAL connection (not the URL) before any mutation."""
    ident = server_identity(conn)
    if require_disposable_db and not DISPOSABLE_DB_RE.match(ident["database"] or ""):
        raise TargetRefused(f"connected database {ident['database']!r} is not a disposable test database")
    if not _addr_is_loopback(ident["server_addr"]):
        raise TargetRefused("server address is not loopback; refused")
    prove_local_server(conn)
    return ident


def verify_bound_connection(conn, url: URL, environ: Optional[Dict[str, str]] = None, *,
                            require_disposable_db: bool = True) -> Dict[str, Any]:
    """Authorise a mutation on THIS connection only: it must be the one the validated URL
    names, pass the effective-server checks, and not be a protected target."""
    env = dict(os.environ) if environ is None else environ
    try:
        dsn = conn.connection.dbapi_connection.get_dsn_parameters()
    except Exception:                                          # noqa: BLE001
        raise TargetRefused("cannot read the connection's effective parameters; refused") from None
    host, port = (url.host or "").lower(), url.port or 5432
    hostaddr = dsn.get("hostaddr")
    mismatched = [k for k, bad in (
        ("dbname", not url.database or dsn.get("dbname") != url.database),
        ("host", (dsn.get("host") or "").lower() != host),
        ("port", str(dsn.get("port") or 5432) != str(port)),
        ("hostaddr", bool(hostaddr) and hostaddr != host
                     and not (host == "localhost" and hostaddr in LOOPBACK_ADDRS)),
        ("options", bool((dsn.get("options") or "").strip()))) if bad]
    if mismatched:
        raise TargetRefused(f"connection parameters differ from the validated URL ({', '.join(mismatched)}); refused")
    ident = verify_effective_server(conn, require_disposable_db=require_disposable_db)
    if ident["database"] != url.database:
        raise TargetRefused(f"connected database {ident['database']!r} is not the one the URL names; refused")
    for p in {port, ident["server_port"] or port}:
        refuse_if_protected(p, ident["database"], env)
    return ident


def verify_connected_target(conn) -> Dict[str, Any]:
    return verify_effective_server(conn, require_disposable_db=True)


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


_ATTR_SQL = text(
    "SELECT a.attname, a.attidentity::text, a.attgenerated::text, a.attacl IS NOT NULL, "
    "a.attoptions, a.attfdwoptions IS NOT NULL, a.attislocal, a.attinhcount, "
    "(SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d WHERE d.adrelid = a.attrelid AND d.adnum = a.attnum), "
    "a.attstattarget, a.attstorage::text, "
    "(SELECT t.typstorage::text FROM pg_type t WHERE t.oid = a.atttypid), a.attcompression::text "
    "FROM pg_attribute a WHERE a.attrelid = ('public.' || :t)::regclass AND a.attnum > 0 "
    "AND NOT a.attisdropped AND a.attname = ANY(:cols)")
_DEP_SQL = text(
    "SELECT a.attname, pg_describe_object(d.classid, d.objid, d.objsubid), d.deptype::text "
    "FROM pg_depend d JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid "
    "WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = ('public.' || :t)::regclass "
    "AND a.attname = ANY(:cols) AND NOT a.attisdropped ORDER BY 1, 2")


# PostgreSQL 17 keeps internal "pg_" entries in attoptions that DDL cannot set; the only one is
# pg_attver (https://www.postgresql.org/docs/17/catalog-pg-attribute.html).  Observed on 17.12:
# every column carries it, and ALTER ... SET/RESET (pg_attver) leaves the stored value unchanged.
_INTERNAL_ATTVER_RE = re.compile(r"pg_attver=[0-9]+")


def has_unowned_options(attoptions: Optional[List[str]], server_version_num: int) -> bool:
    """True unless attoptions is absent or is exactly PostgreSQL 17's internal pg_attver entry."""
    if attoptions is None:
        return False
    return not (170000 <= server_version_num < 180000 and len(attoptions) == 1
                and _INTERNAL_ATTVER_RE.fullmatch(attoptions[0]) is not None)


def changed_column_settings(stattarget: Optional[int], storage: str, type_storage: str,
                            compression: str, server_version_num: int) -> List[str]:
    """Per-column settings (SET STATISTICS / STORAGE / COMPRESSION) that differ from what
    ADD COLUMN leaves behind.  Observed on 16.2 and 17.12: the unset statistics target is -1
    before PostgreSQL 17 and NULL from 17; storage is the column type's own pg_type.typstorage;
    compression is the empty char."""
    unset_target = None if server_version_num >= 170000 else -1
    return [label for label, changed in (("statistics", stattarget != unset_target),
                                         ("storage", storage != type_storage),
                                         ("compression", compression != "")) if changed]


def b2_column_findings(conn, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Everything that hangs off the B2 columns, split into owned and UNOWNED.

    Owned = exactly the manifest's two indexes on their one column.  Anything else that
    depends on a B2 column (extra index, CHECK/FK/UNIQUE constraint, default expression,
    view, trigger, statistics object, publication column list, sequence, ...) or any
    non-plain column attribute (default, identity, generated, ACL, options, inheritance,
    statistics target, storage mode, compression)
    is UNOWNED: DROP COLUMN would delete it silently, so it makes the state INCONSISTENT.
    """
    owned = {(i["table"], i["columns"][0], f"index {i['name']}") for i in manifest["new_indexes"]}
    issues: List[str] = []
    dependents: List[str] = []
    version = int(conn.execute(text("SELECT current_setting('server_version_num')")).scalar())
    for table, cols in manifest["new_columns"].items():
        names = [c["name"] for c in cols]
        for (n, ident, gen, acl, opts, fdw, local, inh, default,
             stattarget, storage, type_storage, compression) in conn.execute(
                _ATTR_SQL, {"t": table, "cols": names}).all():
            issues += [f"UNOWNED_COLUMN_ATTRIBUTE:{table}.{n}:{label}" for label in
                       changed_column_settings(stattarget, storage, type_storage, compression, version)]
            for label, bad in (("default", default is not None), ("identity", ident not in ("", None)),
                               ("generated", gen not in ("", None)), ("acl", acl), ("options", has_unowned_options(opts, version) or fdw),
                               ("inheritance", (not local) or inh != 0)):
                if bad:
                    issues.append(f"UNOWNED_COLUMN_ATTRIBUTE:{table}.{n}:{label}")
        for n, desc, deptype in conn.execute(_DEP_SQL, {"t": table, "cols": names}).all():
            if (table, n, desc) in owned and deptype == "a":
                dependents.append(f"{table}.{n}->{desc}")
            else:
                issues.append(f"UNOWNED_DEPENDENCY:{table}.{n}:{desc}:{deptype}")
    return {"issues": sorted(set(issues)), "owned_dependents": sorted(dependents)}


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
    if not any(i.startswith("MISSING_TABLE") for i in issues):
        findings = b2_column_findings(conn, m)
        issues += findings["issues"]
        owned_dependents = findings["owned_dependents"]
    else:
        owned_dependents = []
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
            "owned_dependents": owned_dependents, "present_by_table": present}


_FP_SQL = text(
    "SELECT 'index', tablename || '.' || indexname || ' ' || indexdef FROM pg_indexes WHERE schemaname = 'public' "
    "AND tablename = ANY(:t) AND NOT (indexname = ANY(:own)) "
    "UNION ALL SELECT 'constraint', conrelid::regclass::text || '.' || conname || ' ' || pg_get_constraintdef(oid) "
    "FROM pg_constraint WHERE conrelid = ANY(ARRAY['public.fighters'::regclass, 'public.fights'::regclass]) "
    "UNION ALL SELECT 'trigger', tgrelid::regclass::text || '.' || tgname FROM pg_trigger "
    "WHERE NOT tgisinternal AND tgrelid = ANY(ARRAY['public.fighters'::regclass, 'public.fights'::regclass]) "
    "UNION ALL SELECT 'default', a.attrelid::regclass::text || '.' || a.attname || ' ' || pg_get_expr(d.adbin, d.adrelid) "
    "FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
    "WHERE d.adrelid = ANY(ARRAY['public.fighters'::regclass, 'public.fights'::regclass]) "
    "AND NOT (a.attname = ANY(:newcols)) "
    "UNION ALL SELECT 'view', schemaname || '.' || viewname FROM pg_views WHERE schemaname = 'public' "
    "ORDER BY 1, 2")


def object_fingerprint(conn, manifest: Dict[str, Any]) -> List[Any]:
    """Every index, constraint, trigger, default and view around the two tables EXCEPT the
    B2-owned ones.  It must be identical before and after a migration step, so nothing can be
    deleted or created implicitly."""
    own = [i["name"] for i in manifest["new_indexes"]]
    new_cols = [c["name"] for cols in manifest["new_columns"].values() for c in cols]
    return [list(r) for r in conn.execute(_FP_SQL, {"t": manifest["touched_tables"], "own": own,
                                                    "newcols": new_cols}).all()]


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

def _run(engine, direction: str, *, allow_data_loss: bool = False,
         environ: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    url = guard_engine(engine, environ)                           # URL + connect path, before any connection
    m = load_manifest()
    sql = load_sql(direction, m)                                  # hash-pinned
    want_before, want_after = (("LEGACY", "APPLIED") if direction == "up" else ("APPLIED", "LEGACY"))
    with engine.connect() as conn:
        with conn.begin():                                        # one transaction; rollback on any error
            ident = verify_bound_connection(conn, url, environ)    # THIS connection performs the mutation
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
            fp_before = object_fingerprint(conn, m)               # last look, still under the exclusive lock
            conn.exec_driver_sql(sql)
            if object_fingerprint(conn, m) != fp_before:
                raise MigrationError(f"{direction} would create or delete an object outside the B2 manifest; "
                                     "transaction rolled back")
            after = inspect_state(conn, m)
            if after["status"] != want_after or after["issues"]:
                raise MigrationError(f"post-{direction} verification failed: {after['status']} "
                                     f"{after['issues']}; transaction rolled back")
    return {"direction": direction, "target": ident, "before": before["status"], "after": after["status"],
            "migration": m["migration_id"], "version": m["version"]}


def apply_forward(engine, *, environ: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    return _run(engine, "up", environ=environ)


def apply_rollback(engine, *, allow_data_loss: bool = False,
                   environ: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """``allow_data_loss`` only permits dropping POPULATED B2 columns; it never overrides the
    ownership/dependency checks (those run first and make the state INCONSISTENT)."""
    return _run(engine, "down", allow_data_loss=allow_data_loss, environ=environ)


def status(engine, *, environ: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    url = guard_engine(engine, environ)
    with engine.connect() as conn:
        ident = verify_bound_connection(conn, url, environ)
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
            out = status(engine, environ=environ)
        elif args.action == "up":
            out = apply_forward(engine, environ=environ)
        else:
            out = apply_rollback(engine, allow_data_loss=args.allow_data_loss, environ=environ)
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
