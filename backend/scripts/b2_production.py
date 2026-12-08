"""
FTR-01B2-2R: production gate for the additive B2 schema migration.

Behaviour follows docs/FTR-01B2_PRODUCTION_READINESS.md (commit 8283498) §6, with the
read-only checks of §3.6 and §4.2 taken verbatim into ``db/b2_production/``.

    python -m scripts.b2_production status --ca CA.pem [--template record.json]
    python -m scripts.b2_production up|down --ca CA.pem --approval record.json --signature record.json.sig \
        --backup-manifest manifest.json --dump sciphr_public_*.dump.gpg --restore-report restore_report.json

The default action is read-only ``status``.  ``up``/``down`` need an unexpired approval record
SIGNED by a key listed in ``db/b2_production/allowed_signers`` (the private key is kept off the
runner host), matching the live target exactly, plus the typed project reference.  Evidence is
the encrypted dump, its manifest from ``scripts.b2_backup`` and the acceptance report from
``scripts.b2_restore_check``.  There is no data-loss override of any kind.

The target comes only from ``SCIPHR_PRODUCTION_DATABASE_URL``.  ``scripts/b2_schema.py``
(local, disposable databases only) is reused but not modified or relaxed.

LIMITS.  The signature authenticates the approver, not the truth of the evidence: a well-formed
manifest and report could be fabricated on the runner host, so the approver must check what they
sign.  Whoever holds the database password and this machine can bypass any client-side program.
Replay is stopped by the server's column numbering, which a migration advances permanently (a
point-in-time restore to before it would undo that).  Table locks do not hold sequences.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

from scripts import b2_schema as b2s

ENV_VAR = "SCIPHR_PRODUCTION_DATABASE_URL"
PROJECT_REF = "crhhtpqdkpulcbnhdrbm"
MIGRATION_COMMIT = "3ad00f3c0fd75aaf35e873d6d21f391b25472266"
RECORD_SCHEMA = "sciphr-b2-approval-2"
BACKUP_SCHEMA = "sciphr-b2-backup-3"
RESTORE_SCHEMA = "sciphr-b2-restore-2"
EXCEPTIONS_SCHEMA = "sciphr-b2-restore-exceptions-1"
BASELINE_FIELDS = ("tables", "sequences", "catalog_security_sha256", "generation", "default_guard", "insert_inventory")
# command tags the migration SQL issues; an event trigger on any of them fires during up or down
MIGRATION_TAGS = {"ALTER TABLE", "COMMENT", "CREATE INDEX", "DROP INDEX"}
SIGNATURE_NAMESPACE = "sciphr-b2-approval"
FREEZE_CHECKS = ("no_write_transactions", "no_other_sessions_for_role", "session_activity_visible",
                 "public_roles_cannot_write", "write_counters_unchanged", "sequences_unchanged", "tables_unchanged")
RESTORE_CHECKS = ("dump_hash_verified", "counts_and_digests_equal", "sequences_S2_equal_S0", "next_ids_beyond_max",
                  "security_state_equal", "default_guard_equal", "insert_gate_equal", "app_smoke_legacy",
                  "app_smoke_applied", "public_roles_refused", "default_acl_public_roles_get_nothing",
                  "migration_cycle_preserves_data", "down_refuses_populated_data", "platform_deviations_covered",
                  "write_path_one_row_expected_id")
SKIPPABLE_CHECK = "write_path_one_row_expected_id"          # plan §3.6: may be recorded as "skipped"
APPROVAL_TYPES = {"up": "H12-8", "down": "H12-R"}
STATES = {"up": ("LEGACY", "APPLIED"), "down": ("APPLIED", "LEGACY")}
BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.dirname(BACKEND)
SQL_DIR = os.path.join(BACKEND, "db", "b2_production")
SIGNERS_FILE = os.path.join(SQL_DIR, "allowed_signers")
EXCEPTIONS_FILE = os.path.join(SQL_DIR, "restore_exceptions.json")
SSH_KEYGEN = (r"C:\Windows\System32\OpenSSH\ssh-keygen.exe", r"C:\Program Files\Git\usr\bin\ssh-keygen.exe",
              "/usr/bin/ssh-keygen")
CODE_PATHS = ("backend/scripts/b2_production.py", "backend/scripts/b2_backup.py",
              "backend/scripts/b2_restore_check.py", "backend/scripts/b2_schema.py",
              "backend/db/b2_migration", "backend/db/b2_production")
MIGRATION_PATHS = ("backend/scripts/b2_schema.py", "backend/db/b2_migration")
OTHER_TABLES = ("events", "event_fights", "predictions_log", "odds_history", "narrative_outcomes")
STATE_DIR = os.path.join(os.path.expanduser("~"), ".sciphr", "b2_gate")

RECORD_KEYS = {
    "": {"schema", "approval_id", "approval_type", "approver", "approved_at", "expires_at", "action",
         "window_start", "window_end", "project", "endpoint", "database", "role", "code", "evidence", "baseline"},
    "endpoint": {"host", "port", "connection_type", "sslmode", "ca_sha256"},
    "database": {"name", "oid", "system_identifier"},
    "role": {"current_user", "session_user"},
    "code": {"migration_commit", "gate_commit", "manifest_version", "up_sha256", "down_sha256"},
    "evidence": {"backup_manifest_sha256", "rehearsal_report_sha256"},
    "baseline": {"state", "tables", "sequences", "catalog_security_sha256", "default_guard",
                 "insert_inventory", "b2_rows", "generation"},
}


class GateRefused(b2s.MigrationError):
    """The gate refused: nothing was (or stays) changed."""


class CommitUnknown(RuntimeError):
    """COMMIT was sent and no answer arrived: the outcome must be checked with ``status``."""


# --------------------------------------------------------------------------- #
# Target policies                                                             #
# --------------------------------------------------------------------------- #

class ProductionPolicy:
    """The only policy the command line can use."""

    name = "production"
    allow_rehearsal_backup = False
    signers_file = SIGNERS_FILE                       # committed; covered by the code identity check
    exceptions_file = EXCEPTIONS_FILE                 # likewise

    def check_url(self, u: URL) -> str:
        """Return the connection type, or refuse."""
        host, port, user = (u.host or ""), u.port, (u.username or "")
        if port == 6543:
            raise GateRefused("transaction pooler (port 6543) is not allowed")
        if port != 5432:
            raise GateRefused("port must be given explicitly as 5432")
        if host == f"db.{PROJECT_REF}.supabase.co":
            kind = "direct"
        elif re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", host) and user.endswith("." + PROJECT_REF):
            kind = "session-pooler"
        else:
            raise GateRefused(f"endpoint does not identify project {PROJECT_REF}")
        if u.database != "postgres":
            raise GateRefused("database must be 'postgres'")
        return kind

    def check_connection(self, conn) -> None:
        return None


class RehearsalPolicy(ProductionPolicy):
    """Disposable local databases only, reachable from Python but never from the command line.
    It applies the local runner's own guards, so it cannot be pointed at a remote server."""

    name = "rehearsal"
    allow_rehearsal_backup = True

    def __init__(self, signers_file: Optional[str] = None, exceptions_file: Optional[str] = None):
        if signers_file:
            self.signers_file = signers_file
        if exceptions_file:
            self.exceptions_file = exceptions_file

    def check_url(self, u: URL) -> str:
        bare = u.set(query={})
        b2s.validate_target_url(bare.render_as_string(hide_password=False), {})
        return "direct"

    def check_connection(self, conn) -> None:
        b2s.verify_effective_server(conn, require_disposable_db=True)


# --------------------------------------------------------------------------- #
# Small helpers                                                               #
# --------------------------------------------------------------------------- #

def _sha_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canon(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _sha_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(_canon(value), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _when(value: Any, field: str) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise GateRefused(f"{field} is not an ISO-8601 time") from None
    if t.tzinfo is None:
        raise GateRefused(f"{field} must carry a time zone")
    return t


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _git(*args: str) -> str:
    r = subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True)
    if r.returncode:
        raise GateRefused(f"cannot verify the code identity (git {args[0]} failed)")
    return r.stdout.strip()


def code_identity() -> Dict[str, str]:
    """Identity of the code about to run.  Refuses uncommitted or drifted migration code."""
    if _git("status", "--porcelain", "--", *CODE_PATHS):
        raise GateRefused("gate or migration code has uncommitted changes")
    if _git("diff", "--name-only", MIGRATION_COMMIT, "HEAD", "--", *MIGRATION_PATHS):
        raise GateRefused(f"migration code differs from approved commit {MIGRATION_COMMIT[:7]}")
    m = b2s.load_manifest()
    for direction in ("up", "down"):
        b2s.load_sql(direction, m)
    return {"migration_commit": MIGRATION_COMMIT, "gate_commit": _git("rev-parse", "HEAD"),
            "manifest_version": m["version"], "up_sha256": m["files"]["up"]["sha256_lf"],
            "down_sha256": m["files"]["down"]["sha256_lf"]}


# --------------------------------------------------------------------------- #
# Approval record and evidence files (all checked BEFORE connecting)          #
# --------------------------------------------------------------------------- #

def read_bytes(path: str, label: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except (OSError, TypeError) as exc:
        raise GateRefused(f"{label} unreadable ({type(exc).__name__})") from None


def verify_signature(body: bytes, signature_path: str, signer: str, signers_file: str) -> None:
    """The approval authority: an SSH signature over exactly these bytes by ``signer``."""
    lines = read_bytes(signers_file, "allowed signers file").decode("utf-8", "replace").splitlines()
    if not [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]:
        raise GateRefused("no approval authority key is configured (allowed_signers is empty)")
    if not signature_path or not os.path.isfile(signature_path):
        raise GateRefused("approval is not signed (signature file not found)")
    if not re.fullmatch(r"[A-Za-z0-9._@+-]{3,128}", signer or ""):
        raise GateRefused("approver is blank or not a valid signer name")
    tool = next((p for p in SSH_KEYGEN if os.path.isfile(p)), None)
    if tool is None:
        raise GateRefused("ssh-keygen not found; the signature cannot be verified")
    done = subprocess.run([tool, "-Y", "verify", "-f", signers_file, "-I", signer, "-n", SIGNATURE_NAMESPACE,
                           "-s", signature_path], input=body, capture_output=True)
    if done.returncode != 0:
        raise GateRefused("approval signature does not verify for this approver and this record")


def parse_record(body: bytes) -> Dict[str, Any]:
    try:
        rec = json.loads(body.decode("utf-8"))
        if not isinstance(rec, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        raise GateRefused(f"approval record unreadable ({type(exc).__name__})") from None
    for section, keys in RECORD_KEYS.items():
        part = rec if not section else rec.get(section)
        if not isinstance(part, dict) or set(part) != keys:
            have = set(part) if isinstance(part, dict) else set()
            raise GateRefused(f"approval record {section or 'top level'}: missing {sorted(keys - have)}, "
                              f"unknown {sorted(have - keys)}")
    return rec


def check_record(rec: Dict[str, Any], action: str, code: Dict[str, str], now: dt.datetime) -> None:
    if rec["schema"] != RECORD_SCHEMA:
        raise GateRefused("unknown approval record schema")
    if rec["action"] != action or rec["approval_type"] != APPROVAL_TYPES[action]:
        raise GateRefused(f"'{action}' needs an {APPROVAL_TYPES[action]} approval for '{action}'")
    if not str(rec["approver"] or "").strip():
        raise GateRefused("approver is blank")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{7,63}", str(rec["approval_id"] or "")):
        raise GateRefused("approval_id must be 8-64 characters: letters, digits, . _ -")
    if rec["project"] != PROJECT_REF:
        raise GateRefused("approval is for a different project")
    approved, expires = _when(rec["approved_at"], "approved_at"), _when(rec["expires_at"], "expires_at")
    start, end = _when(rec["window_start"], "window_start"), _when(rec["window_end"], "window_end")
    if approved > now:
        raise GateRefused("approved_at is in the future")
    if now >= expires:
        raise GateRefused("approval has expired")
    if not start <= now <= end:
        raise GateRefused("outside the approved window")
    if rec["code"] != code:
        differing = sorted(k for k in code if rec["code"].get(k) != code[k])
        raise GateRefused(f"code identity differs from the approval ({', '.join(differing)})")
    if rec["endpoint"]["sslmode"] != "verify-full":
        raise GateRefused("approval must require sslmode=verify-full")
    if rec["baseline"]["state"] != STATES[action][0]:
        raise GateRefused(f"approved baseline state must be {STATES[action][0]} for '{action}'")
    guard = rec["baseline"]["default_guard"]
    if not isinstance(guard, dict) or guard.get("direct_nextval") is not True:
        raise GateRefused("approved default guard is not a direct nextval")
    if action == "down" and rec["baseline"]["b2_rows"] != {"fights": 0, "fighters": 0}:
        raise GateRefused("'down' approval must record zero populated B2 rows")


def _evidence_json(path: str, label: str, expected_sha: str, schema: str) -> Dict[str, Any]:
    body = read_bytes(path, label)
    if hashlib.sha256(body).hexdigest() != expected_sha:
        raise GateRefused(f"{label} does not match the approved SHA-256")
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        raise GateRefused(f"{label} is not a structured record") from None
    if not isinstance(data, dict) or data.get("schema") != schema:
        raise GateRefused(f"{label} is not a {schema} record")
    return data


# --------------------------------------------------------------------------- #
# Platform deviations of a restored copy                                      #
# --------------------------------------------------------------------------- #

def load_exceptions(path: str) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(read_bytes(path, "restore exceptions file").decode("utf-8"))
        if data["schema"] != EXCEPTIONS_SCHEMA:
            raise ValueError("schema")
        out = {e["id"]: e for e in data["exceptions"]}
        if len(out) != len(data["exceptions"]):
            raise ValueError("duplicate id")
    except (ValueError, KeyError, TypeError):
        raise GateRefused("restore exceptions file is malformed") from None
    return out


def deviation(platform: Dict[str, Any], kind: str, name: str) -> Dict[str, Any]:
    """One platform item the restored copy does not reproduce, described from the SOURCE inventory."""
    ident, item = f"{kind}:{name}", platform[kind][name]
    fires = False
    if kind == "event_triggers":
        event, enabled, tags = item[0], item[1], item[2]
        fires = enabled != "D" and event != "login" and (tags is None or bool(MIGRATION_TAGS & set(tags)))
    return {"id": ident, "kind": kind, "name": name, "sha256": _sha_json([ident, item]),
            "referenced_by_public": platform["references"].get(ident, []), "fires_on_migration": fires}


def exception_problem(dev: Dict[str, Any], exceptions: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """None only if a documented exception covers exactly this definition and nothing rules it out."""
    if dev["kind"] == "server":
        return "a different server major version cannot be excepted"
    if dev["referenced_by_public"]:
        return "objects in schema public refer to it"
    entry = exceptions.get(dev["id"])
    if entry is None:
        return "no documented exception"
    if entry.get("sha256") != dev["sha256"]:
        return "the exception was written for a different definition"
    if not all(str(entry.get(k) or "").strip() for k in ("reason", "verification", "approved_by")):
        return "the exception lacks reason, verification or approved_by"
    if dev["fires_on_migration"] and entry.get("acknowledges_migration_ddl") is not True:
        return "it fires on migration DDL and the exception does not acknowledge that"
    return None


def check_deviations(man: Dict[str, Any], rep: Dict[str, Any], exceptions_file: str) -> None:
    """Attributes are recomputed from the manifest, never taken from the report."""
    platform, listed = man["platform"], rep["platform_deviations"]
    exceptions = load_exceptions(exceptions_file)
    seen = set()
    for entry in listed:
        dev = deviation(platform, entry["kind"], entry["name"])
        if dev["sha256"] != entry["sha256"]:
            raise GateRefused(f"restore report misdescribes {dev['id']}")
        problem = exception_problem(dev, exceptions)
        if problem:
            raise GateRefused(f"restore deviation {dev['id']} is not excepted: {problem}")
        seen.add(dev["id"])
    # event triggers are never reproduced, so a report that omits one is incomplete
    omitted = sorted(n for n in platform["event_triggers"] if f"event_triggers:{n}" not in seen)
    if omitted:
        raise GateRefused(f"restore report omits event triggers: {', '.join(omitted)}")


def check_evidence(rec: Dict[str, Any], action: str, manifest_path: str, report_path: str, dump_path: str,
                   policy, code: Dict[str, str]) -> None:
    """Bind the approval to one encrypted dump, its snapshot and sequence checks, and an explicit
    restore acceptance of that same dump."""
    man = _evidence_json(manifest_path, "backup manifest", rec["evidence"]["backup_manifest_sha256"], BACKUP_SCHEMA)
    rep = _evidence_json(report_path, "restore report", rec["evidence"]["rehearsal_report_sha256"], RESTORE_SCHEMA)
    if not dump_path or not os.path.isfile(dump_path):
        raise GateRefused("encrypted dump file not found")

    def need(ok: bool, why: str) -> None:
        if not ok:
            raise GateRefused(why)

    try:
        dump = man["dump"]
        need(man["project"] == PROJECT_REF, "backup manifest is for a different project")
        need(man["database"] == rec["database"], "backup was taken from a different database")
        need(man["tool_commit"] == code["gate_commit"], "backup was made by different code")
        need(re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{8}-[0-9]+", str(man["snapshot_id"])) is not None,
             "backup has no exported snapshot id")
        need(os.path.getsize(dump_path) == dump["bytes_encrypted"] and _sha_file(dump_path) == dump["sha256_encrypted"],
             "dump file is not the one the manifest describes")
        need(bool(man["sequences_S0"]["rows"]) and man["sequences_S0"] == man["sequences_S1"],
             "sequence state changed during the backup (S0/S1)")
        need(len(man["tables"]) == 7 and man["tables"] == man["tables_after_dump"], "tables changed during the backup")
        if not (man["mode"] == "rehearsal" and policy.allow_rehearsal_backup):
            need(man["mode"] == "freeze", "backup is a rehearsal without a write freeze, not a migration baseline")
            checks = man["freeze_checks"]
            need(set(checks) == set(FREEZE_CHECKS) and all(v is True for v in checks.values()),
                 "write freeze checks are missing or failed")

        need(rep["manifest_sha256"] == rec["evidence"]["backup_manifest_sha256"], "restore report is for another manifest")
        need(rep["dump_sha256_plain"] == dump["sha256_plain"] and rep["dump_sha256_encrypted"] == dump["sha256_encrypted"],
             "restore report is for another dump")
        need(rep["tool_commit"] == code["gate_commit"], "restore check was run by different code")
        need(rep["sequences_S2"] == man["sequences_S0"], "restored sequences differ from the backup (S2)")
        need(rep["tables_restored"] == man["tables"], "restored counts or digests differ from the backup")
        results = rep["checks"]
        need(set(results) == set(RESTORE_CHECKS), "restore report does not list every acceptance check")
        failed = sorted(k for k, v in results.items() if not (v is True or (k == SKIPPABLE_CHECK and v == "skipped")))
        need(not failed, f"restore acceptance failed: {', '.join(failed)}")
        need(rep["accepted"] is True, "restore report does not record acceptance")
        check_deviations(man, rep, policy.exceptions_file)

        start, end = _when(man["start_utc"], "backup start"), _when(man["end_utc"], "backup end")
        restored, approved = _when(rep["completed_utc"], "restore completion"), _when(rec["approved_at"], "approved_at")
        need(start <= end <= restored <= approved, "order must be: backup, then restore acceptance, then approval")
        # The backup must be of the very state being approved.  A rollback therefore needs a backup
        # taken after the migration; the pre-migration one is stale (catalog and generation moved on).
        need(man["state"] == STATES[action][0] == rec["baseline"]["state"],
             f"'{action}' needs a backup of the {STATES[action][0]} schema")
        backed_up = {"tables": man["tables"], "sequences": man["sequences_S0"],
                     "catalog_security_sha256": _sha_json({"security": man["security"], "catalog": man["catalog"]}),
                     "generation": man["generation"], "default_guard": man["default_guard"],
                     "insert_inventory": man["insert_inventory"]}
        stale = [k for k in BASELINE_FIELDS if _canon(backed_up[k]) != rec["baseline"][k]]
        need(not stale, f"approved baseline differs from the backup it cites: {', '.join(stale)}")
    except (KeyError, TypeError) as exc:
        raise GateRefused(f"evidence record incomplete ({type(exc).__name__}: {exc})") from None


def claim_approval(approval_id: str, state_dir: str) -> str:
    """Consume the identifier BEFORE any write; a failed run still consumes it."""
    used = os.path.join(state_dir, "used")
    os.makedirs(used, exist_ok=True)
    path = os.path.join(used, approval_id)
    try:
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(_now().isoformat())
    except FileExistsError:
        raise GateRefused("this approval identifier has already been used") from None
    return path


# --------------------------------------------------------------------------- #
# Connection                                                                  #
# --------------------------------------------------------------------------- #

def build_engine(environ: Dict[str, str], ca_file: str, policy):
    stray = sorted(k for k in environ if k.upper().startswith("PG"))
    if stray:
        raise GateRefused(f"unset libpq environment variables first: {', '.join(stray)}")
    raw = environ.get(ENV_VAR)
    if not raw:
        raise GateRefused(f"{ENV_VAR} is not set (DATABASE_URL and backend/.env are never used)")
    try:
        u = make_url(raw)
    except Exception:                                          # noqa: BLE001
        raise GateRefused(f"{ENV_VAR} cannot be parsed") from None
    if not u.drivername.startswith("postgresql") or u.query or "?" in raw.split("@")[-1]:
        raise GateRefused("only a PostgreSQL URL without query parameters is accepted")
    if not u.host or "," in u.host or not u.username or not u.database:
        raise GateRefused("URL must name one host, a user and a database")
    kind = policy.check_url(u)
    if not ca_file or not os.path.isfile(ca_file):
        raise GateRefused("--ca must name the server CA certificate file")
    ca_file = os.path.abspath(ca_file)
    u = u.set(drivername="postgresql+psycopg2",
              query={"sslmode": "verify-full", "sslrootcert": ca_file.replace("\\", "/"),
                     "connect_timeout": "15", "application_name": "sciphr-b2-gate"})
    engine = create_engine(u)
    b2s.verify_connect_path(engine)
    endpoint = {"host": u.host, "port": u.port or 5432, "connection_type": kind,
                "sslmode": "verify-full", "ca_sha256": _sha_file(ca_file)}
    return engine, endpoint


def connect(engine):
    try:
        return engine.connect()
    except Exception as exc:                                   # noqa: BLE001  (message may name the host)
        raise GateRefused(f"cannot connect with verified TLS ({type(exc).__name__})") from None


def verify_connection(conn, engine, policy) -> None:
    """The connection that will do the work is the one the URL describes, over verified TLS."""
    raw = conn.connection.dbapi_connection
    dsn, u = raw.get_dsn_parameters(), engine.url
    wrong = [name for name, bad in (
        ("host", dsn.get("host") != u.host),
        ("port", str(dsn.get("port")) != str(u.port or 5432)),
        ("dbname", dsn.get("dbname") != u.database),
        ("user", dsn.get("user") != u.username),
        ("sslmode", dsn.get("sslmode") != "verify-full"),
        ("sslrootcert", dsn.get("sslrootcert") != u.query["sslrootcert"]),
        ("options", bool((dsn.get("options") or "").strip())),
        ("tls", not raw.info.ssl_in_use)) if bad]
    if wrong:
        raise GateRefused(f"connection differs from the validated target ({', '.join(wrong)})")
    policy.check_connection(conn)


# --------------------------------------------------------------------------- #
# Observation (SELECT only)                                                   #
# --------------------------------------------------------------------------- #

def _sql(name: str) -> List[str]:
    with open(os.path.join(SQL_DIR, name), encoding="utf-8") as fh:
        body = re.sub(r"--[^\n]*", "", fh.read())
    return [s.strip() for s in re.findall(r"(?:'[^']*'|[^';])+", body) if s.strip()]


def _query(conn, sql: str) -> Dict[str, Any]:
    cur = conn.connection.cursor()          # same connection and transaction; no parameter parsing
    try:
        cur.execute(sql)
        return _canon({"columns": [d[0] for d in cur.description], "rows": cur.fetchall()})
    finally:
        cur.close()


_NOT_OWN = "NOT (c.relname = ANY(ARRAY[{own}]))"
SECURITY_SQL = {
    "relations": "SELECT c.relname, c.relkind::text, pg_get_userbyid(c.relowner), c.relrowsecurity, c.relforcerowsecurity, "
                 "c.relacl::text, c.reloptions::text FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND {not_own} ORDER BY 1, 2",
    "column_acl": "SELECT c.relname, a.attname, a.attacl::text FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                  "WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL ORDER BY 1, 2",
    "schema": "SELECT pg_get_userbyid(nspowner), nspacl::text FROM pg_namespace WHERE nspname = 'public'",
    "default_acl": "SELECT pg_get_userbyid(defaclrole), defaclnamespace::regnamespace::text, defaclobjtype::text, defaclacl::text "
                   "FROM pg_default_acl ORDER BY 1, 2, 3",
    "policies": "SELECT * FROM pg_policies WHERE schemaname = 'public' ORDER BY tablename, policyname",
    "roles": "SELECT rolname, rolsuper, rolinherit, rolbypassrls, rolcanlogin FROM pg_roles "
             "WHERE rolname IN ('anon', 'authenticated', 'service_role', current_user) ORDER BY 1",
    "memberships": "SELECT pg_get_userbyid(roleid), pg_get_userbyid(member), admin_option FROM pg_auth_members "
                   "WHERE pg_get_userbyid(member) IN ('anon', 'authenticated', current_user) ORDER BY 1, 2, 3",
    "triggers": "SELECT t.tgrelid::regclass::text, t.tgname, t.tgenabled::text, pg_get_triggerdef(t.oid) FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal ORDER BY 1, 2",
    "rules": "SELECT tablename, rulename, definition FROM pg_rules WHERE schemaname = 'public' ORDER BY 1, 2",
    "event_triggers": "SELECT evtname, evtevent, evtenabled::text, evtfoid::regprocedure::text FROM pg_event_trigger ORDER BY 1",
    "publications": "SELECT pubname, tablename FROM pg_publication_tables WHERE schemaname = 'public' ORDER BY 1, 2",
    "routines": "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, p.proacl::text FROM pg_proc p "
                "WHERE p.pronamespace = 'public'::regnamespace ORDER BY 1",
}
CATALOG_SQL = {
    "columns": "SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default, ordinal_position "
               "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 7",
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint "
                   "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
    "indexes": "SELECT x.tablename, x.indexname, x.indexdef, i.indisvalid FROM pg_indexes x JOIN pg_index i "
               "ON i.indexrelid = format('%I.%I', x.schemaname, x.indexname)::regclass WHERE x.schemaname = 'public' ORDER BY 1, 2",
    "dependencies": "SELECT pg_describe_object(classid, objid, objsubid), refobjid::regclass::text, refobjsubid, deptype::text "
                    "FROM pg_depend WHERE refclassid = 'pg_class'::regclass AND refobjid IN "
                    "(SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r') ORDER BY 1, 2, 3",
}


# Highest column number ever used, dropped ones included.  A migration advances it for good, so an
# approval bound to it cannot be replayed from any machine, even after 'down' restores the schema.
GENERATION_SQL = ("SELECT c.relname, max(a.attnum)::int FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                  "WHERE c.oid IN ('public.fighters'::regclass, 'public.fights'::regclass) AND a.attnum > 0 "
                  "GROUP BY 1 ORDER BY 1")


def observe(conn, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the approval is compared with.  Settings changed for reading are rolled back
    to the savepoint, so the migration SQL runs with the session's own settings."""
    own = ", ".join(f"'{i['name']}'" for i in manifest["new_indexes"])
    sp = conn.begin_nested()
    try:
        for s in ("SET LOCAL search_path = pg_catalog", "SET LOCAL quote_all_identifiers = off",
                  "SET LOCAL TimeZone = 'UTC'", "SET LOCAL DateStyle = 'ISO, YMD'", "SET LOCAL extra_float_digits = 1"):
            conn.execute(text(s))
        tables = {}
        for stmt in _sql("table_digests.sql"):
            for tbl, count, digest in _query(conn, stmt)["rows"]:
                tables[tbl] = {"count": count, "digest": digest}
        sequences = _query(conn, _sql("sequence_record.sql")[0])
        guard_res = _query(conn, _sql("default_guard.sql")[0])
        gate_res = _query(conn, _sql("insert_gate.sql")[0])
        generation = dict(_query(conn, GENERATION_SQL)["rows"])
        security = {k: _query(conn, v.format(not_own=_NOT_OWN.format(own=own)))["rows"] for k, v in SECURITY_SQL.items()}
        catalog = {k: _query(conn, v)["rows"] for k, v in CATALOG_SQL.items()}
    finally:
        sp.rollback()

    cols = sequences["columns"]
    for row in sequences["rows"]:
        r = dict(zip(cols, row))
        if not (r["sequence"] and r["owner"] and r["readable"] and r["last_value"] is not None and r["is_called"] is not None):
            raise GateRefused(f"sequence record incomplete or unreadable: {r['sequence']}")
    if len(guard_res["rows"]) != 1:
        raise GateRefused("default guard did not return exactly one row")
    guard = dict(zip(guard_res["columns"], guard_res["rows"][0]))
    # inventory only: whether objects FIRE depends on the session's replication mode (§6.2)
    skip = {"replication_role", "fires", "blocking", "blocking_count", "gate_clean", "fingerprint"}
    inventory = [{k: v for k, v in zip(gate_res["columns"], row) if k not in skip} for row in gate_res["rows"]]
    return {"tables": tables, "sequences": sequences, "default_guard": guard, "insert_inventory": inventory,
            "generation": generation, "security": security, "catalog": catalog,
            "catalog_security_sha256": _sha_json({"security": security, "catalog": catalog})}


_USER_SCHEMA = "n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema', 'public')"
_MEMBER = "EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{cat}'::regclass AND d.objid = {oid} AND d.deptype = 'e')"
PLATFORM_SQL = {
    "extensions": "SELECT e.extname, json_build_array(e.extversion, n.nspname) FROM pg_extension e "
                  "JOIN pg_namespace n ON n.oid = e.extnamespace",
    # a schema is described by its owner and the objects in it that no extension owns
    "schemas": "SELECT n.nspname, json_build_array(pg_get_userbyid(n.nspowner), ARRAY("
               "SELECT 'relation ' || c.relname FROM pg_class c WHERE c.relnamespace = n.oid AND c.relkind <> 'i' AND NOT "
               + _MEMBER.format(cat="pg_class", oid="c.oid") +
               " UNION ALL SELECT 'routine ' || p.oid::regprocedure::text FROM pg_proc p WHERE p.pronamespace = n.oid AND NOT "
               + _MEMBER.format(cat="pg_proc", oid="p.oid") + " ORDER BY 1)) FROM pg_namespace n WHERE " + _USER_SCHEMA,
    "event_triggers": "SELECT evtname, json_build_array(evtevent, evtenabled::text, evttags, evtfoid::regprocedure::text, "
                      "md5(pg_get_functiondef(evtfoid))) FROM pg_event_trigger",
    "publications": "SELECT p.pubname, json_build_array(p.puballtables, p.pubinsert, p.pubupdate, p.pubdelete, "
                    "p.pubtruncate, p.pubviaroot, pg_get_userbyid(p.pubowner), ARRAY(SELECT t.schemaname || '.' || t.tablename "
                    "FROM pg_publication_tables t WHERE t.pubname = p.pubname ORDER BY 1)) FROM pg_publication p",
    # setting values are hashed: some platforms keep secrets in them
    "database_settings": "SELECT coalesce(r.rolname, '-') || ':' || split_part(c, '=', 1), md5(c) FROM pg_db_role_setting s "
                         "LEFT JOIN pg_roles r ON r.oid = s.setrole CROSS JOIN unnest(s.setconfig) c "
                         "WHERE s.setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())",
    "role_settings": "SELECT r.rolname || ':' || split_part(c, '=', 1), md5(c) FROM pg_db_role_setting s "
                     "JOIN pg_roles r ON r.oid = s.setrole CROSS JOIN unnest(s.setconfig) c WHERE s.setdatabase = 0",
    "default_acl": "SELECT pg_get_userbyid(defaclrole) || ':' || defaclnamespace::regnamespace::text || ':' || defaclobjtype::text, "
                   "(SELECT json_agg(a::text ORDER BY a::text) FROM unnest(defaclacl) a) FROM pg_default_acl "
                   "WHERE defaclnamespace NOT IN (0, 'public'::regnamespace)",
    "database": "SELECT 'locale', json_build_array(pg_encoding_to_char(encoding), datcollate, datctype) FROM pg_database "
                "WHERE datname = current_database()",
    "server": "SELECT 'major', current_setting('server_version_num')::int / 10000",
}
# everything in public whose TEXT could name something outside it (function bodies are not in pg_depend)
PUBLIC_TEXT_SQL = (
    "SELECT 'routine ' || p.oid::regprocedure::text, pg_get_functiondef(p.oid) FROM pg_proc p "
    "WHERE p.pronamespace = 'public'::regnamespace AND p.prokind IN ('f', 'p') AND NOT " + _MEMBER.format(cat="pg_proc", oid="p.oid") +
    " UNION ALL SELECT 'view ' || c.relname, pg_get_viewdef(c.oid) FROM pg_class c "
    "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('v', 'm')"
    " UNION ALL SELECT 'default ' || d.adrelid::regclass::text, pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d "
    "JOIN pg_class c ON c.oid = d.adrelid WHERE c.relnamespace = 'public'::regnamespace"
    " UNION ALL SELECT 'constraint ' || conname, pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE connamespace = 'public'::regnamespace"
    " UNION ALL SELECT 'index ' || indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
    " UNION ALL SELECT 'trigger ' || t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal"
    " UNION ALL SELECT 'policy ' || policyname, coalesce(qual, '') || ' ' || coalesce(with_check, '') FROM pg_policies "
    "WHERE schemaname = 'public'")
EXTENSION_ROUTINES_SQL = (
    "SELECT DISTINCT e.extname, p.proname FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid "
    "JOIN pg_proc p ON p.oid = d.objid WHERE d.classid = 'pg_proc'::regclass AND d.refclassid = 'pg_extension'::regclass "
    "AND d.deptype = 'e'")


def platform_inventory(conn) -> Dict[str, Any]:
    """What exists outside schema public, and what in public names it.  SELECT only."""
    sp = conn.begin_nested()
    try:
        conn.execute(text("SET LOCAL search_path = pg_catalog"))
        out: Dict[str, Any] = {kind: dict(_query(conn, sql)["rows"]) for kind, sql in PLATFORM_SQL.items()}
        texts = _query(conn, PUBLIC_TEXT_SQL)["rows"]
        routines = _query(conn, EXTENSION_ROUTINES_SQL)["rows"]
        # not compared: kept so that a reviewer can read what each trigger really does
        out["definitions"] = dict(_query(conn, "SELECT evtname, pg_get_functiondef(evtfoid) FROM pg_event_trigger")["rows"])
    finally:
        sp.rollback()
    patterns = {f"schemas:{s}": rf'(?<![\w."])"?{re.escape(s)}"?\.' for s in out["schemas"]}
    for ext in out["extensions"]:
        names = [re.escape(name) for owner, name in routines if owner == ext]
        if names and ext != "plpgsql":
            patterns[f"extensions:{ext}"] = rf'\b(?:{"|".join(names)})\s*\('
    out["references"] = {}
    for ident, pattern in patterns.items():
        hits = sorted({label for label, body in texts if re.search(pattern, body or "", re.I)})
        if hits:
            out["references"][ident] = hits
    return out


def identity(conn) -> Dict[str, Any]:
    name, oid, cur_user, ses_user = conn.execute(text(
        "SELECT current_database(), (SELECT oid::bigint FROM pg_database WHERE datname = current_database()), "
        "current_user, session_user")).one()
    system = None
    sp = conn.begin_nested()
    try:
        system = str(conn.execute(text("SELECT system_identifier FROM pg_control_system()")).scalar())
        sp.commit()
    except Exception:                                          # noqa: BLE001  (restricted on some hosts)
        sp.rollback()
    return {"database": {"name": name, "oid": int(oid), "system_identifier": system},
            "role": {"current_user": cur_user, "session_user": ses_user}}


def _compare(rec: Dict[str, Any], obs: Dict[str, Any]) -> None:
    base = rec["baseline"]
    drift = [k for k in ("generation", "catalog_security_sha256", "tables", "sequences", "default_guard",
                         "insert_inventory")
             if _canon(obs[k]) != base[k]]
    if drift:
        raise GateRefused(f"live database differs from the approved baseline: {', '.join(drift)}")
    if obs["default_guard"].get("direct_nextval") is not True:
        raise GateRefused("predictions_log.id default is not a direct nextval")


# --------------------------------------------------------------------------- #
# Actions                                                                     #
# --------------------------------------------------------------------------- #

def status(*, ca_file: str, environ: Optional[Dict[str, str]] = None, policy=None,
           code: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Read-only.  The database itself rejects writes in this transaction."""
    environ = dict(os.environ) if environ is None else environ
    policy = policy or ProductionPolicy()
    engine, endpoint = build_engine(environ, ca_file, policy)
    manifest = b2s.load_manifest()
    try:
        with connect(engine) as conn:
            with conn.begin() as tx:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                verify_connection(conn, engine, policy)
                conn.execute(text("SET LOCAL row_security = off"))
                state = b2s.inspect_state(conn, manifest)
                ident = identity(conn)
                obs = observe(conn, manifest) if state["status"] in ("LEGACY", "APPLIED") else None
                b2_rows = b2s.b2_data_rows(conn, manifest) if state["status"] == "APPLIED" else None
                tx.rollback()
    finally:
        engine.dispose()
    out = {"project": PROJECT_REF, "endpoint": endpoint, **ident, "state": state["status"], "issues": state["issues"]}
    if code is not None:
        out["code"] = code
    if obs:
        obs.pop("security")
        obs.pop("catalog")
        out["baseline"] = {"state": state["status"], "b2_rows": b2_rows, **obs}
    return out


def template(observed: Dict[str, Any], action: str) -> Dict[str, Any]:
    """A record with every observed field filled in and every authority field BLANK."""
    if "baseline" not in observed or observed["baseline"]["state"] != STATES[action][0]:
        raise GateRefused(f"state must be {STATES[action][0]} to prepare a '{action}' record")
    return {"schema": RECORD_SCHEMA, "approval_id": "", "approval_type": APPROVAL_TYPES[action], "approver": "",
            "approved_at": "", "expires_at": "", "action": action, "window_start": "", "window_end": "",
            "project": PROJECT_REF, "endpoint": observed["endpoint"], "database": observed["database"],
            "role": observed["role"], "code": observed["code"],
            "evidence": {"backup_manifest_sha256": "", "rehearsal_report_sha256": ""},
            "baseline": observed["baseline"]}


def migrate(action: str, *, approval_path: str, signature_path: str, manifest_path: str, report_path: str,
            dump_path: str, ca_file: str, confirm: Callable[[], str], environ: Optional[Dict[str, str]] = None,
            policy=None, state_dir: str = STATE_DIR,
            code_check: Callable[[], Dict[str, str]] = code_identity) -> Dict[str, Any]:
    if action not in STATES:
        raise GateRefused("unknown action")
    environ = dict(os.environ) if environ is None else environ
    policy = policy or ProductionPolicy()
    log: Dict[str, Any] = {"action": action, "policy": policy.name, "started": _now().isoformat(), "outcome": "refused"}
    try:
        # ---- before connecting
        body = read_bytes(approval_path, "approval record")
        rec = parse_record(body)
        log["approval_id"] = str(rec["approval_id"])[:64]
        verify_signature(body, signature_path, str(rec["approver"]), policy.signers_file)
        log["approver"] = rec["approver"]
        code = code_check()
        check_record(rec, action, code, _now())
        check_evidence(rec, action, manifest_path, report_path, dump_path, policy, code)
        engine, endpoint = build_engine(environ, ca_file, policy)
        if endpoint != rec["endpoint"]:
            raise GateRefused(f"endpoint differs from the approval "
                              f"({', '.join(k for k in endpoint if endpoint[k] != rec['endpoint'][k])})")
        manifest = b2s.load_manifest()
        sql = b2s.load_sql(action, manifest)
        if (confirm() or "").strip() != PROJECT_REF:
            raise GateRefused("project reference was not typed correctly")
        log.update(endpoint=endpoint, code=code, record_sha256=hashlib.sha256(body).hexdigest())
        try:
            result = _apply(engine, action, rec, manifest, sql, policy, state_dir, log)
        finally:
            _quietly(engine.dispose)
    except CommitUnknown:
        log["outcome"] = "COMMIT OUTCOME UNKNOWN - run status"
        _finish_log(log, state_dir)
        raise
    except BaseException as exc:
        log["reason"] = str(exc)[:500] if isinstance(exc, b2s.MigrationError) else type(exc).__name__
        _finish_log(log, state_dir)
        raise
    # ---- COMMITTED.  Nothing from here on may turn this into a reported failure.
    log["outcome"] = "committed"
    problem = _finish_log(log, state_dir)
    if problem:
        result["audit_warning"] = (f"THE MIGRATION COMMITTED, but its final audit record could not be written "
                                   f"({problem}). The 'committing' record precedes it; run status to confirm.")
    return result


def _quietly(call) -> None:
    try:
        call()
    except Exception:                                          # noqa: BLE001
        pass


def _say(message: str, stream=None) -> None:
    try:
        print(message, file=stream or sys.stdout, flush=True)
    except Exception:                                          # noqa: BLE001  (closed pipe, encoding)
        pass


def _finish_log(log: Dict[str, Any], state_dir: str) -> Optional[str]:
    """Best effort; never raises.  Returns the failure type if the record could not be written."""
    log["finished"] = _now().isoformat()
    try:
        _write_log(log, state_dir)
        return None
    except Exception as exc:                                   # noqa: BLE001
        _say(f"AUDIT RECORD NOT WRITTEN ({type(exc).__name__}): {json.dumps(_canon(log))[:4000]}", sys.stderr)
        return type(exc).__name__


def _write_log(log: Dict[str, Any], state_dir: str) -> None:
    folder = os.path.join(state_dir, "records")
    os.makedirs(folder, exist_ok=True)
    name = _now().strftime("%Y%m%dT%H%M%S%fZ") + f"_{log['action']}_{os.urandom(3).hex()}.json"
    with open(os.path.join(folder, name), "x", encoding="utf-8") as fh:
        json.dump(_canon(log), fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())


def _apply(engine, action, rec, manifest, sql, policy, state_dir, log) -> Dict[str, Any]:
    before_state, after_state = STATES[action]
    conn = connect(engine)
    try:
        tx = conn.begin()                                     # one connection, one transaction
        try:
            verify_connection(conn, engine, policy)
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text("SET LOCAL row_security = off"))
            conn.execute(text("LOCK TABLE public.fighters, public.fights IN ACCESS EXCLUSIVE MODE"))
            conn.execute(text("LOCK TABLE " + ", ".join(f"public.{t}" for t in OTHER_TABLES) + " IN SHARE MODE"))

            ident = identity(conn)                                                       # 1
            for key in ("database", "role"):
                if ident[key] != rec[key]:
                    raise GateRefused(f"{key} identity differs from the approval")

            expires, end = _when(rec["expires_at"], "expires_at"), _when(rec["window_end"], "window_end")

            def in_time(label):
                server_now = conn.execute(text("SELECT clock_timestamp()")).scalar()
                if server_now >= expires or server_now > end or server_now < _when(rec["window_start"], "window_start"):
                    raise GateRefused(f"approval not valid on the server clock ({label})")

            in_time("before")                                                            # 2
            claim_approval(rec["approval_id"], state_dir)

            state = b2s.inspect_state(conn, manifest)                                    # 3
            if state["status"] != before_state or state["issues"]:
                raise GateRefused(f"state is {state['status']} (need {before_state}); issues={state['issues']}")
            pre = observe(conn, manifest)                                                # 4 (S4)
            _compare(rec, pre)
            log["before"] = {"state": state["status"], "tables": pre["tables"], "sequences": pre["sequences"]}
            if action == "down":                                                         # 4a
                held = b2s.b2_data_rows(conn, manifest)
                log["b2_rows"] = held
                if any(held.values()):
                    raise GateRefused(f"rollback refused: B2 columns hold data {held}; there is no override")
            fingerprint = b2s.object_fingerprint(conn, manifest)

            conn.exec_driver_sql(sql)                                                    # 5

            after = b2s.inspect_state(conn, manifest)                                    # 6
            if after["status"] != after_state or after["issues"]:
                raise GateRefused(f"postcondition: state {after['status']} {after['issues']}")
            if b2s.object_fingerprint(conn, manifest) != fingerprint:
                raise GateRefused("postcondition: an object outside the manifest changed")
            post = observe(conn, manifest)                                               # S5
            if post["tables"] != pre["tables"]:
                raise GateRefused("postcondition: row counts or legacy digests changed")
            if post["sequences"] != _canon(rec["baseline"]["sequences"]):
                raise GateRefused("postcondition: sequence record differs from the approval")
            if post["default_guard"] != pre["default_guard"] or post["insert_inventory"] != pre["insert_inventory"]:
                raise GateRefused("postcondition: prediction default or insert behaviour changed")
            if post["security"] != pre["security"]:
                changed = sorted(k for k in pre["security"] if pre["security"][k] != post["security"][k])
                raise GateRefused(f"postcondition: security state changed ({', '.join(changed)})")
            if action == "up" and any(b2s.b2_data_rows(conn, manifest).values()):
                raise GateRefused("postcondition: new columns are not all NULL")
            in_time("before commit")
            log["after"] = {"state": after["status"], "tables": post["tables"], "sequences": post["sequences"],
                            "catalog_security_sha256": post["catalog_security_sha256"]}
            # no audit trail, no migration: this record must be on disk before COMMIT is sent
            _write_log({**log, "outcome": "committing - confirm with status", "finished": _now().isoformat()}, state_dir)
        except BaseException:
            tx.rollback()
            raise
        try:
            tx.commit()                                                                  # 7
        except Exception as exc:                               # noqa: BLE001
            raise CommitUnknown(f"commit outcome unknown ({type(exc).__name__}); run status") from None
    finally:
        _quietly(conn.close)
    return {"action": action, "before": before_state, "after": after_state, "approval_id": rec["approval_id"],
            "migration": manifest["migration_id"], "version": manifest["version"]}


# --------------------------------------------------------------------------- #
# Command line                                                                #
# --------------------------------------------------------------------------- #

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2 production gate (default: read-only status)")
    ap.add_argument("action", nargs="?", default="status", choices=["status", "up", "down"])
    ap.add_argument("--ca", help="server CA certificate (PEM)")
    ap.add_argument("--approval")
    ap.add_argument("--signature", help="ssh-keygen -Y signature of the approval record")
    ap.add_argument("--backup-manifest")
    ap.add_argument("--dump", help="the encrypted dump named by the manifest")
    ap.add_argument("--restore-report")
    ap.add_argument("--template", help="status only: write an approval record with authority fields blank")
    ap.add_argument("--template-action", choices=["up", "down"], default="up")
    args = ap.parse_args(argv)
    try:
        if args.action == "status":
            code = None
            if args.template:
                code = code_identity()
            out = status(ca_file=args.ca, code=code)
            if args.template:
                with open(args.template, "x", encoding="utf-8") as fh:
                    json.dump(template(out, args.template_action), fh, indent=2)
            brief = {k: v for k, v in out.items() if k != "baseline"}
            if "baseline" in out:
                brief["rows"] = {t: v["count"] for t, v in out["baseline"]["tables"].items()}
                brief["catalog_security_sha256"] = out["baseline"]["catalog_security_sha256"]
                brief["b2_rows"] = out["baseline"]["b2_rows"]
            print(json.dumps(brief, indent=2))
        else:
            needed = (args.approval, args.signature, args.backup_manifest, args.dump, args.restore_report)
            if not all(needed):
                raise GateRefused("writes need --approval, --signature, --backup-manifest, --dump and --restore-report")
            out = migrate(args.action, approval_path=args.approval, signature_path=args.signature,
                          manifest_path=args.backup_manifest, report_path=args.restore_report, dump_path=args.dump,
                          ca_file=args.ca,
                          confirm=lambda: input(f"Type the project reference to run '{args.action}' on PRODUCTION: "))
            _say(json.dumps(out, indent=2))
            if "audit_warning" in out:
                _say("WARNING: " + out["audit_warning"], sys.stderr)
        return 0
    except CommitUnknown as exc:
        print(f"UNKNOWN: {exc}", file=sys.stderr)
        return 3
    except b2s.MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:                                   # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)      # never connection details
        return 2


if __name__ == "__main__":
    sys.exit(main())
