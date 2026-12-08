"""
Read-only backup and manifest generator for the B2 migration (the H12-6b generator).

One exported snapshot supplies the counts and digests and the custom-format dump, which is
streamed straight into AES-256 encryption (no plaintext copy on disk).  Roles and metadata
captures are encrypted beside it.  The manifest holds no row data and no secrets.

    SCIPHR_PRODUCTION_DATABASE_URL=... python -m scripts.b2_backup \
        --ca CA.pem --out DIR_OUTSIDE_THE_REPOSITORY --pg-bin DIR [--freeze]

``--freeze`` asks for a migration baseline.  The mode is recorded as ``freeze`` only if every
measured check passes.  The checks detect writes and visible writers; they are NOT an enforced
write freeze and cannot prove that an application is suspended: the operator must suspend every
writer and the approver must confirm it.

The only backend the runner can prove to be its own while sampling is the sampling one.  Every
other session of the same role counts.  Behind a connection pooler, backends left over from this
tool's own pg_dump/pg_dumpall cannot be told apart from anyone else's, so freeze mode fails
there; use the direct connection for a migration baseline.

SELECT, pg_dump and pg_dumpall only.  The passphrase is random and stored only protected by
Windows DPAPI beside the backup: copy it to a password manager.  Windows only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from scripts import b2_production as gate
from scripts import b2_schema as b2s


def utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gpg_path() -> str:
    for candidate in (r"C:\Program Files\Git\usr\bin\gpg.exe", shutil.which("gpg")):
        if candidate and os.path.isfile(candidate):
            return candidate
    raise gate.GateRefused("gpg not found")


def gpg_args(passfile: str) -> List[str]:
    return [gpg_path(), "--batch", "--yes", "--quiet", "--no-symkey-cache", "--pinentry-mode", "loopback",
            "--passphrase-file", passfile.replace("\\", "/")]


def _powershell(script: str, **kw) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, check=True, **kw).stdout.strip()


def protect_passphrase(passphrase: str, path: str) -> None:
    out = _powershell("$p=[Console]::In.ReadLine(); ConvertTo-SecureString $p -AsPlainText -Force | "
                      "ConvertFrom-SecureString", input=passphrase + "\n")
    with open(path, "w", encoding="ascii") as fh:
        fh.write(out)


def unprotect_passphrase(path: str) -> str:
    return _powershell("$s=Get-Content -Raw $env:SCIPHR_KEYFILE | ConvertTo-SecureString; "
                       "[Net.NetworkCredential]::new('', $s).Password", env=dict(os.environ, SCIPHR_KEYFILE=path))


def encrypt_stream(command: List[str], env: Dict[str, str], out_path: str, passfile: str) -> Dict[str, Any]:
    """producer stdout -> SHA-256 -> gpg.  Verifies that the file decrypts to the hashed bytes."""
    producer = subprocess.Popen(command, stdout=subprocess.PIPE, env=env)
    enc = subprocess.Popen(gpg_args(passfile) + ["--symmetric", "--cipher-algo", "AES256", "--output",
                                                 out_path.replace("\\", "/")], stdin=subprocess.PIPE)
    plain, size = hashlib.sha256(), 0
    for chunk in iter(lambda: producer.stdout.read(1 << 20), b""):
        plain.update(chunk)
        size += len(chunk)
        enc.stdin.write(chunk)
    enc.stdin.close()
    rc_producer, rc_enc = producer.wait(), enc.wait()
    if rc_producer or rc_enc or not size:
        if os.path.exists(out_path):
            os.remove(out_path)
        raise gate.GateRefused(f"backup stream failed (producer {rc_producer}, gpg {rc_enc}, {size} bytes)")
    if hashlib.sha256(decrypt(out_path, passfile)).hexdigest() != plain.hexdigest():
        raise gate.GateRefused("encrypted file does not decrypt to what was written")
    return {"file": os.path.basename(out_path), "sha256_plain": plain.hexdigest(), "bytes_plain": size,
            "sha256_encrypted": gate._sha_file(out_path), "bytes_encrypted": os.path.getsize(out_path)}


def decrypt(path: str, passfile: str) -> bytes:
    return subprocess.run(gpg_args(passfile) + ["--decrypt", path.replace("\\", "/")],
                          capture_output=True, check=True).stdout


def capture_queries() -> List[str]:
    with open(os.path.join(gate.SQL_DIR, "captures.sql"), encoding="utf-8") as fh:
        body = re.sub(r"--[^\n]*", "", fh.read())
    return [s.strip() for s in re.findall(r"(?:'[^']*'|[^';])+", body) if s.strip()]


def _captures(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for i, stmt in enumerate(capture_queries()):
        sp = conn.begin_nested()
        try:
            out[f"q{i:02d}"] = {"sql": stmt, "result": gate._query(conn, stmt)}
        except Exception as exc:                               # noqa: BLE001  (recorded, not hidden)
            out[f"q{i:02d}"] = {"sql": stmt, "error": type(exc).__name__}
        finally:
            sp.rollback()
    return out


def _read_only(conn) -> None:
    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    conn.execute(text("SET LOCAL row_security = off"))


# application_name is deliberately not used: a pooler rewrites it, and any client can choose it
OTHER_SESSIONS_SQL = (
    "SELECT pid, backend_start::text, coalesce(application_name, '') AS application_name, state, "
    "backend_xid IS NOT NULL AS writing FROM pg_stat_activity WHERE datname = current_database() "
    "AND pid <> pg_backend_pid() AND usename = current_user ORDER BY pid")


def freeze_sample(conn) -> Dict[str, Any]:
    """What can be observed about writers right now (SELECT only)."""
    one = lambda sql: conn.execute(text(sql)).scalar()
    return {
        "write_transactions": one("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                  "AND pid <> pg_backend_pid() AND backend_xid IS NOT NULL"),
        "role_sessions": [dict(r) for r in conn.execute(text(OTHER_SESSIONS_SQL)).mappings()],
        # without this, other roles' transaction ids read as NULL and a writer would be invisible
        "sees_all_activity": one("SELECT pg_has_role(current_user, 'pg_read_all_stats', 'USAGE')"),
        "public_write_grants": one(
            "SELECT count(*) FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname IN ('anon', 'authenticated') "
            "AND c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')"),
        "write_counters": [list(r) for r in conn.execute(text(
            "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del FROM pg_stat_user_tables "
            "WHERE schemaname = 'public' ORDER BY 1")).all()],
    }


def freeze_checks(before: Dict[str, Any], after: Dict[str, Any], man: Dict[str, Any]) -> Dict[str, bool]:
    return {
        "no_write_transactions": before["write_transactions"] == 0 and after["write_transactions"] == 0,
        "no_other_sessions_for_role": not before["role_sessions"] and not after["role_sessions"],
        "session_activity_visible": before["sees_all_activity"] is True and after["sees_all_activity"] is True,
        "public_roles_cannot_write": before["public_write_grants"] == 0 and after["public_write_grants"] == 0,
        "write_counters_unchanged": before["write_counters"] == after["write_counters"],
        "sequences_unchanged": man["sequences_S0"] == man["sequences_S1"],
        "tables_unchanged": man["tables"] == man["tables_after_dump"],
    }


def run_backup(*, ca_file: str, out_root: str, pg_bin: str, environ: Optional[Dict[str, str]] = None,
               policy=None, freeze: bool = False, code_check=gate.code_identity) -> str:
    """Returns the new backup directory."""
    environ = dict(os.environ) if environ is None else environ
    policy = policy or gate.ProductionPolicy()
    engine, endpoint = gate.build_engine(environ, ca_file, policy)
    out_root = os.path.abspath(out_root)
    if os.path.commonpath([out_root, gate.REPO]) == gate.REPO:
        raise gate.GateRefused("backups must be written outside the repository")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = os.path.join(out_root, stamp)
    os.makedirs(out)
    subprocess.run(["icacls", out, "/inheritance:r", "/grant:r", os.environ["USERNAME"] + ":(OI)(CI)F"],
                   check=True, capture_output=True)
    manifest = b2s.load_manifest()
    tool_commit = code_check()["gate_commit"]
    private = tempfile.mkdtemp(prefix="sciphr_backup_")
    try:
        passfile, pgpass = os.path.join(private, "pass"), os.path.join(private, "pgpass")
        passphrase = secrets.token_urlsafe(32)
        protect_passphrase(passphrase, os.path.join(out, "passphrase.dpapi"))
        with open(passfile, "w", newline="") as fh:
            fh.write(passphrase)
        u = engine.url
        esc = lambda v: str(v).replace("\\", "\\\\").replace(":", "\\:")
        with open(pgpass, "w", newline="") as fh:
            fh.write(":".join(esc(v) for v in (u.host, u.port or 5432, "*", u.username, u.password or "")) + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PG") and k != gate.ENV_VAR}
        env.update(PGPASSFILE=pgpass, PGSSLMODE="verify-full", PGSSLROOTCERT=os.path.abspath(ca_file),
                   PGCONNECT_TIMEOUT="15")
        target = ["-h", u.host, "-p", str(u.port or 5432), "-U", u.username, "--no-password"]
        man: Dict[str, Any] = {"schema": gate.BACKUP_SCHEMA, "tool_commit": tool_commit, "project": gate.PROJECT_REF,
                               "endpoint": endpoint, "start_utc": utc()}
        with gate.connect(engine) as conn:
            with conn.begin():
                _read_only(conn)
                gate.verify_connection(conn, engine, policy)
                before = freeze_sample(conn)

        with gate.connect(engine) as a:
            with a.begin():
                _read_only(a)
                gate.verify_connection(a, engine, policy)
                man["snapshot_id"] = a.execute(text("SELECT pg_export_snapshot()")).scalar()
                man.update(gate.identity(a))
                state = b2s.inspect_state(a, manifest)
                obs = gate.observe(a, manifest)
                man.update(state=state["status"], tables=obs["tables"], sequences_S0=obs["sequences"],
                           default_guard=obs["default_guard"], insert_inventory=obs["insert_inventory"],
                           generation=obs["generation"], security=obs["security"], catalog=obs["catalog"],
                           platform=gate.platform_inventory(a))
                captures = _captures(a)
                stem = os.path.join(out, f"sciphr_public_{stamp}.dump.gpg")
                man["dump"] = encrypt_stream(
                    [os.path.join(pg_bin, "pg_dump"), *target, f"--snapshot={man['snapshot_id']}",
                     "--format=custom", "--schema=public", u.database], env, stem, passfile)

        with gate.connect(engine) as conn:
            with conn.begin():
                _read_only(conn)
                after = gate.observe(conn, manifest)
        man["sequences_S1"] = after["sequences"]
        man["tables_after_dump"] = after["tables"]
        man["roles"] = encrypt_stream(
            [os.path.join(pg_bin, "pg_dumpall"), *target, "-l", u.database, "--roles-only", "--no-role-passwords"],
            env, os.path.join(out, f"sciphr_roles_{stamp}.sql.gpg"), passfile)
        captured = os.path.join(private, "captures.json")
        with open(captured, "w", encoding="utf-8") as fh:
            json.dump(captures, fh, default=str)
        man["captures"] = encrypt_stream([sys.executable, "-c", "import shutil,sys; shutil.copyfileobj(open(sys.argv[1],'rb'), sys.stdout.buffer)", captured],
                                         env, os.path.join(out, f"sciphr_captures_{stamp}.json.gpg"), passfile)
        with gate.connect(engine) as conn:
            with conn.begin():
                _read_only(conn)
                after_sample = freeze_sample(conn)
        man["freeze_checks"] = freeze_checks(before, after_sample, man)
        man["other_sessions"] = {"before": before["role_sessions"], "after": after_sample["role_sessions"]}
        man["mode"] = "freeze" if freeze and all(man["freeze_checks"].values()) else "rehearsal"
        man["end_utc"] = utc()
        with open(os.path.join(out, "manifest.json"), "x", encoding="utf-8") as fh:
            json.dump(man, fh, indent=2, default=str)
    finally:
        engine.dispose()
        shutil.rmtree(private, ignore_errors=True)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only encrypted backup of the production public schema")
    ap.add_argument("--ca", required=True)
    ap.add_argument("--out", required=True, help="parent folder outside the repository")
    ap.add_argument("--pg-bin", required=True, help="folder holding pg_dump and pg_dumpall (17+)")
    ap.add_argument("--freeze", action="store_true", help="require a migration baseline (writers suspended)")
    args = ap.parse_args(argv)
    try:
        out = run_backup(ca_file=args.ca, out_root=args.out, pg_bin=args.pg_bin, freeze=args.freeze)
        print(out)
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
            man = json.load(fh)
        print("mode", man["mode"], json.dumps(man["freeze_checks"]))
        for when, sessions in man["other_sessions"].items():
            for s in sessions:
                print(f"other session ({when}): pid {s['pid']} app {s['application_name']!r} state {s['state']} "
                      f"since {s['backend_start']}")
        print("manifest sha256", gate._sha_file(os.path.join(out, "manifest.json")))
        print("Copy the passphrase (passphrase.dpapi) into a password manager now.")
        if args.freeze and man["mode"] != "freeze":
            print("REFUSED as a baseline: freeze checks failed; saved as a rehearsal only", file=sys.stderr)
            return 1
        return 0
    except b2s.MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:                                   # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
