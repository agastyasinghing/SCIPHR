"""
Restore one backup into a new disposable loopback cluster and record acceptance (plan §5.3/§5.4).

    python -m scripts.b2_restore_check --backup DIR --pg-bin DIR

Writes ``DIR/restore_report.json``.  Every check is run here; none is typed in.  The cluster,
which holds an unencrypted copy of the data, is deleted afterwards.  Never contacts production:
every connection made by this program is to 127.0.0.1.  Windows only (passphrase is DPAPI).

Anything outside schema public that the copy lacks or changes is a DEVIATION.  The restore is not
accepted unless every one has an entry in ``db/b2_production/restore_exceptions.json`` pinned to
the exact source definition.  Extensions this PostgreSQL installation offers are recreated first.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

import psycopg2
from sqlalchemy import create_engine, text

from scripts import b2_backup as bk
from scripts import b2_production as gate
from scripts import b2_schema as b2s

DB = "sciphr_rehearsal_restore"
SECURITY_KEYS = ("relations", "column_acl", "schema", "default_acl", "policies", "roles", "memberships",
                 "triggers", "rules", "publications", "routines")
CATALOG_KEYS = ("columns", "constraints", "indexes")
FAILURE_LOGS = ("predictions_log_insert_failed", "'value_bet' failed", "'sharp_money' failed", "context build failed")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _canon_acl(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("{") and "/" in value:
        return "{" + ",".join(sorted(value[1:-1].split(","))) + "}"
    return value


def _ranked(columns: List[List]) -> List[List]:
    """Column ORDER within a table, not attribute numbers: dropped columns leave gaps in the source
    that a restored copy does not have."""
    seen: Dict[str, int] = {}
    out = []
    for row in sorted(columns, key=lambda r: (r[0], r[-1])):
        seen[row[0]] = seen.get(row[0], 0) + 1
        out.append(row[:-1] + [seen[row[0]]])
    return out


def comparable(security: Dict[str, List], catalog: Dict[str, List]) -> Dict[str, List[str]]:
    """Order-independent form of what a restored copy must reproduce in schema public.  Everything
    outside it is judged separately by ``platform_deviations``."""
    out = {}
    for key in SECURITY_KEYS:
        rows = security[key]
        if key == "default_acl":
            rows = [r for r in rows if r[1] in ("public", "-")]
        out[key] = sorted(json.dumps([_canon_acl(v) for v in r]) for r in rows)
    for key in CATALOG_KEYS:
        rows = _ranked(catalog[key]) if key == "columns" else catalog[key]
        out[key] = sorted(json.dumps(r) for r in rows)
    return out


def gate_view(inventory: List[Dict[str, Any]]) -> List[str]:
    return sorted(json.dumps([r["kind"], r["enabled"], r["timing"], r["definition"], r["function_definition"]])
                  for r in inventory if not r["builtin_fk_check"] and r["kind"] != "table")


class Cluster:
    def __init__(self, pg_bin: str, work: str):
        self.bin, self.work, self.port = pg_bin, work, free_port()
        self.data = os.path.join(work, "data")
        self.password = secrets.token_urlsafe(24)
        self.superuser = "rehearsal_admin"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PG") and k not in ("DATABASE_URL", gate.ENV_VAR)}
        self.env["PGPASSWORD"] = self.password

    def exe(self, name: str) -> str:
        return os.path.join(self.bin, name)

    def start(self) -> None:
        pw = os.path.join(self.work, "pw")
        with open(pw, "w", newline="") as fh:
            fh.write(self.password)
        subprocess.run([self.exe("initdb"), "-D", self.data, "-U", self.superuser, "-A", "scram-sha-256",
                        "--pwfile", pw, "-E", "UTF8"], check=True, capture_output=True)
        subprocess.run([self.exe("pg_ctl"), "-D", self.data, "-l", os.path.join(self.work, "server.log"), "-o",
                        f"-p {self.port} -c listen_addresses=127.0.0.1", "-w", "start"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self) -> None:
        subprocess.run([self.exe("pg_ctl"), "-D", self.data, "-m", "fast", "-w", "stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def connect(self, user: Optional[str] = None, db: str = DB, auto: bool = True):
        c = psycopg2.connect(host="127.0.0.1", port=self.port, user=user or self.superuser, password=self.password, dbname=db)
        c.autocommit = auto
        return c

    def sql(self, statement: str, args=None, user: Optional[str] = None, db: str = DB):
        c = self.connect(user, db)
        try:
            cur = c.cursor()
            cur.execute(statement, args)
            return cur.fetchall() if cur.description else None
        finally:
            c.close()

    def url(self, user: str, driver: str = "postgresql") -> str:
        return f"{driver}://{urllib.parse.quote(user)}:{self.password}@127.0.0.1:{self.port}/{DB}"


def observe(cluster: Cluster, role: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    engine = create_engine(cluster.url(role, "postgresql+psycopg2"))
    try:
        with engine.connect() as conn:
            with conn.begin() as tx:
                conn.execute(text("SET LOCAL row_security = off"))
                state = b2s.inspect_state(conn, manifest)["status"]
                obs = gate.observe(conn, manifest)
                obs["platform"] = gate.platform_inventory(conn)
                tx.rollback()
    finally:
        engine.dispose()
    return {"state": state, **obs}


def recreate_extensions(cluster: Cluster, platform: Dict[str, Any]) -> None:
    """Best effort, before pg_restore.  Whatever cannot be recreated shows up as a deviation."""
    available = {r[0] for r in cluster.sql("SELECT name FROM pg_available_extensions")}
    for name, (version, schema) in sorted(platform["extensions"].items()):
        if name == "plpgsql" or name not in available or schema == "public":
            continue
        try:
            cluster.sql(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            owner = platform["schemas"].get(schema, [None])[0]
            if owner:
                cluster.sql(f'ALTER SCHEMA "{schema}" OWNER TO "{owner}"')
            cluster.sql(f'CREATE EXTENSION "{name}" SCHEMA "{schema}"')
        except psycopg2.Error:
            pass


def recreate_publications(cluster: Cluster, platform: Dict[str, Any]) -> None:
    """Publications with no tables can be reproduced exactly; others stay deviations."""
    for name, (all_tables, ins, upd, dele, trunc, via_root, owner, tables) in sorted(platform["publications"].items()):
        if all_tables or tables:
            continue
        publish = ", ".join(op for op, on in (("insert", ins), ("update", upd), ("delete", dele), ("truncate", trunc)) if on)
        try:
            cluster.sql(f'CREATE PUBLICATION "{name}" WITH (publish = \'{publish}\', '
                        f'publish_via_partition_root = {str(via_root).lower()})')
            cluster.sql(f'ALTER PUBLICATION "{name}" OWNER TO "{owner}"')
        except psycopg2.Error:
            pass


def platform_deviations(source: Dict[str, Any], copy: Dict[str, Any], exceptions) -> List[Dict[str, Any]]:
    """Every source item that is missing or different in the copy, with whether it is excepted."""
    out = []
    for kind in sorted(gate.PLATFORM_SQL):
        for name in sorted(source[kind]):
            reproduced = copy[kind].get(name) == source[kind][name] and kind != "event_triggers"
            if not reproduced:
                dev = gate.deviation(source, kind, name)
                dev["change"] = "differs" if name in copy[kind] else "missing"
                dev["problem"] = gate.exception_problem(dev, exceptions)
                out.append(dev)
    return out


def restore(cluster: Cluster, man: Dict[str, Any], dump: bytes, roles_sql: str) -> List[str]:
    """§5.3.  Returns the adjustments made (their effect is judged by the comparisons)."""
    adjustments: List[str] = []
    lines = []
    for line in roles_sql.replace("\r\n", "\n").split("\n"):
        if "session_preload_libraries" in line:
            adjustments.append("removed a session_preload_libraries role setting")
            continue
        lines.append(line)
    done = subprocess.run([cluster.exe("psql"), "-h", "127.0.0.1", "-p", str(cluster.port), "-U", cluster.superuser,
                           "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-q"], input="\n".join(lines).encode(),
                          env=cluster.env, capture_output=True)
    if done.returncode:
        raise gate.GateRefused("roles could not be recreated: " + done.stderr.decode(errors="replace")[:300])
    role = man["role"]["current_user"]
    cluster.sql(f"ALTER ROLE \"{role}\" PASSWORD '{cluster.password}'", db="postgres")
    cluster.sql(f'CREATE DATABASE {DB} TEMPLATE template0 OWNER "{role}"', db="postgres")
    cluster.sql("DROP SCHEMA public")
    recreate_extensions(cluster, man["platform"])
    done = subprocess.run([cluster.exe("pg_restore"), "-h", "127.0.0.1", "-p", str(cluster.port), "-U", cluster.superuser,
                           "--exit-on-error", f"--dbname={DB}"], input=dump, env=cluster.env, capture_output=True)
    if done.returncode:
        raise gate.GateRefused("pg_restore failed")
    # what a schema dump does not carry
    recreate_publications(cluster, man["platform"])
    if any(e.startswith("=") and "U" in e.split("/")[0]
           for _, acl in man["security"]["schema"] for e in str(acl).strip("{}").split(",")):
        cluster.sql("GRANT USAGE ON SCHEMA public TO PUBLIC")
        adjustments.append("re-applied PUBLIC usage on schema public")
    for creator, schema, kind, acl in man["security"]["default_acl"]:
        if schema == "-" and kind == "f" and not any(e.startswith("=") for e in acl.strip("{}").split(",")):
            cluster.sql(f'ALTER DEFAULT PRIVILEGES FOR ROLE "{creator}" REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC')
            adjustments.append(f"re-applied global function default for {creator}")
    return adjustments


class Backend:
    def __init__(self, cluster: Cluster, role: str, label: str):
        self.port, self.path = free_port(), os.path.join(cluster.work, f"app_{label}.log")
        self.env = {k: v for k, v in cluster.env.items() if k != "PGPASSWORD"}
        self.env.update(DATABASE_URL=cluster.url(role, "postgresql+psycopg2"), PYTHONUTF8="1")
        for key in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT_ID",
                    "SENTRY_DSN", "UPSTASH_REDIS_URL"):
            self.env[key] = ""                      # set but empty, so backend/.env cannot supply them

    def http(self, path: str, body=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                         data=json.dumps(body).encode() if body else None,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read())

    def __enter__(self):
        self.log = open(self.path, "w")
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port",
                                      str(self.port)], cwd=gate.BACKEND, env=self.env, stdout=self.log,
                                     stderr=subprocess.STDOUT)
        for _ in range(180):
            try:
                self.http("/health")
                return self
            except Exception:                                  # noqa: BLE001
                if self.proc.poll() is not None:
                    break
                time.sleep(1)
        self.__exit__()
        raise gate.GateRefused("the backend did not start against the restored copy")

    def logs(self) -> str:
        self.log.flush()
        with open(self.path, errors="replace") as fh:
            return fh.read()

    def __exit__(self, *exc):
        self.proc.terminate()
        self.proc.wait(30)
        self.log.close()


def _fighters(cluster: Cluster):
    first = cluster.sql("SELECT f.name FROM fighters f JOIN fights x ON x.r_name = f.name GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")
    second = cluster.sql("SELECT name FROM fighters WHERE name <> %s ORDER BY (wins + losses) DESC NULLS LAST, name LIMIT 1", (first[0][0],))
    return first[0][0], second[0][0]


def app_smoke(cluster: Cluster, role: str, label: str) -> bool:
    """T1-T3, T5 (GET) and T4 (direct SQL)."""
    name, _ = _fighters(cluster)
    with Backend(cluster, role, label) as app:
        quoted = urllib.parse.quote(name)
        fighters = app.http("/fighters?limit=5000")
        app.http(f"/fighter/{quoted}")
        history = app.http(f"/fighter/{quoted}/history")
        card = app.http("/historical-scorecard")
        logs = app.logs()
    n_fighters = cluster.sql("SELECT count(*) FROM fighters")[0][0]
    n_logs = cluster.sql("SELECT count(*) FROM predictions_log")[0][0]
    odds_all = cluster.sql("SELECT count(*) FROM odds_history")[0][0]
    odds_role = cluster.sql("SELECT count(*) FROM public.odds_history", user=role)[0][0]
    return (all(s in logs for s in ("db_connected", "model_loaded", "orchestrator_ready"))
            and not re.search(r"permission denied|row-level security|InsufficientPrivilege", logs)
            and fighters["count"] == min(n_fighters, 5000) and history["count"] > 0 and card.get("total") == n_logs
            and odds_role == odds_all)


def public_refused(cluster: Cluster, tables: List[str]) -> bool:
    c = cluster.connect(auto=False)
    cur = c.cursor()
    try:
        for role in ("anon", "authenticated"):
            for t in tables:
                for statement in (f"SELECT 1 FROM public.{t} LIMIT 1", f"INSERT INTO public.{t} DEFAULT VALUES",
                                  f"UPDATE public.{t} SET id = id", f"DELETE FROM public.{t}", f"TRUNCATE public.{t}",
                                  f"SELECT nextval('public.{t}_id_seq')"):
                    cur.execute(f"SET ROLE {role}")        # a missing role raises: fail closed
                    try:
                        cur.execute(statement)
                        return False
                    except psycopg2.errors.InsufficientPrivilege:
                        pass
                    finally:
                        c.rollback()
        return True
    except psycopg2.Error:
        return False
    finally:
        c.close()


def default_acl_closed(cluster: Cluster, role: str) -> bool:
    c = cluster.connect(role, auto=False)
    cur = c.cursor()
    try:
        cur.execute("CREATE TABLE public.zz_probe (id bigserial)")
        cur.execute("CREATE FUNCTION public.zz_probe_f() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        for public_role in ("anon", "authenticated"):
            cur.execute("SELECT has_table_privilege(%s, 'public.zz_probe', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE') "
                        "OR has_sequence_privilege(%s, 'public.zz_probe_id_seq', 'USAGE, SELECT, UPDATE') "
                        "OR has_function_privilege(%s, 'public.zz_probe_f()', 'EXECUTE')", (public_role,) * 3)
            if cur.fetchone()[0]:
                return False
        return True
    except psycopg2.Error:
        return False
    finally:
        c.rollback()
        c.close()


def run_b2(cluster: Cluster, role: str, action: str) -> bool:
    env = {k: v for k, v in cluster.env.items() if k != "PGPASSWORD"}
    env[b2s.ENV_VAR] = cluster.url(role)
    return subprocess.run([sys.executable, os.path.join("scripts", "b2_schema.py"), action], cwd=gate.BACKEND,
                          env=env, capture_output=True).returncode == 0


def write_path(cluster: Cluster, role: str, man: Dict[str, Any], manifest) -> Any:
    """One /predict on the disposable copy, only after the §3.6 preconditions; else "skipped"."""
    obs = observe(cluster, role, manifest)
    cols = obs["sequences"]["columns"]
    row = dict(zip(cols, next(r for r in obs["sequences"]["rows"] if r[0] == "public.predictions_log_id_seq")))
    clean = not any(r["kind"] != "table" and r["enabled"] != "D" and not r["builtin_fk_check"] for r in obs["insert_inventory"])
    if not (obs["sequences"] == man["sequences_S0"] and row["seqincrement"] == 1 and row["seqcache"] == 1
            and obs["default_guard"]["direct_nextval"] and clean):
        return "skipped"
    expected = row["last_value"] + (1 if row["is_called"] else 0)
    first, second = _fighters(cluster)
    before = cluster.sql("SELECT count(*) FROM predictions_log")[0][0]
    with Backend(cluster, role, "write") as app:
        app.http("/predict", {"fighter1": first, "fighter2": second, "fight_id": 1})
        logs = app.logs()
    count, top = cluster.sql("SELECT count(*), max(id) FROM predictions_log")[0]
    return count == before + 1 and top == expected and not any(s in logs for s in FAILURE_LOGS)


def probe(check, *args) -> Any:
    """A check that cannot complete has failed."""
    try:
        return check(*args)
    except Exception as exc:                                   # noqa: BLE001
        print(f"{check.__name__} did not complete: {type(exc).__name__}", file=sys.stderr)
        return False


def acceptance(cluster: Cluster, man: Dict[str, Any], checks: Dict[str, Any], exceptions) -> Dict[str, Any]:
    manifest = b2s.load_manifest()
    role = man["role"]["current_user"]
    obs = observe(cluster, role, manifest)
    deviations = platform_deviations(man["platform"], obs["platform"], exceptions)
    checks["platform_deviations_covered"] = not any(d["problem"] for d in deviations)
    s2, tables = obs["sequences"], obs["tables"]
    checks["counts_and_digests_equal"] = tables == man["tables"]
    checks["sequences_S2_equal_S0"] = s2 == man["sequences_S0"]
    beyond = []
    for r in s2["rows"]:
        rec = dict(zip(s2["columns"], r))
        top = cluster.sql(f'SELECT coalesce(max(id), 0) FROM {rec["owned_by"].rsplit(".", 1)[0]}')[0][0]
        beyond.append(rec["last_value"] + (rec["seqincrement"] if rec["is_called"] else 0) > top)
    checks["next_ids_beyond_max"] = bool(beyond) and all(beyond)
    source, copy = comparable(man["security"], man["catalog"]), comparable(obs["security"], obs["catalog"])
    differences = sorted(k for k in source if source[k] != copy[k])
    checks["security_state_equal"] = not differences
    checks["default_guard_equal"] = (obs["default_guard"]["direct_nextval"] is True and
                                     obs["default_guard"]["default_expression"] == man["default_guard"]["default_expression"])
    checks["insert_gate_equal"] = gate_view(obs["insert_inventory"]) == gate_view(man["insert_inventory"])
    checks["app_smoke_legacy"] = probe(app_smoke, cluster, role, "first")
    checks["public_roles_refused"] = public_refused(cluster, sorted(man["tables"]))
    checks["default_acl_public_roles_get_nothing"] = default_acl_closed(cluster, role)

    unchanged = lambda: (lambda o: o["tables"] == man["tables"] and o["sequences"] == man["sequences_S0"])(observe(cluster, role, manifest))
    # the local runner proves locality by reading a file through the server: grant that on the copy only
    cluster.sql(f'GRANT pg_read_server_files TO "{role}"')
    cluster.sql(f'GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) TO "{role}"')
    start = obs["state"]
    cycle = ("up", "down", "up") if start == "LEGACY" else ("down", "up", "down")
    checks["migration_cycle_preserves_data"] = all(run_b2(cluster, role, a) and unchanged() for a in cycle)
    if observe(cluster, role, manifest)["state"] != "APPLIED":
        run_b2(cluster, role, "up")
    checks["app_smoke_applied"] = probe(app_smoke, cluster, role, "applied")
    row_id = cluster.sql("SELECT min(id) FROM fights")[0][0]
    cluster.sql("UPDATE public.fights SET source_fight_url = 'restore-check' WHERE id = %s", (row_id,))
    refused = not run_b2(cluster, role, "down")
    intact = cluster.sql("SELECT source_fight_url FROM fights WHERE id = %s", (row_id,))[0][0] == "restore-check"
    cluster.sql("UPDATE public.fights SET source_fight_url = NULL WHERE id = %s", (row_id,))
    checks["down_refuses_populated_data"] = refused and intact and run_b2(cluster, role, "down") and unchanged()
    if start == "APPLIED":
        run_b2(cluster, role, "up")
    cluster.sql(f'REVOKE pg_read_server_files FROM "{role}"')
    cluster.sql(f'REVOKE EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) FROM "{role}"')
    checks["write_path_one_row_expected_id"] = probe(write_path, cluster, role, man, manifest)
    return {"sequences_S2": s2, "tables_restored": tables, "security_differences": differences,
            "platform_deviations": deviations}


def run_check(*, backup_dir: str, pg_bin: str, code_check=gate.code_identity,
              exceptions_file: str = gate.EXCEPTIONS_FILE) -> Dict[str, Any]:
    backup_dir = os.path.abspath(backup_dir)
    tool_commit = code_check()["gate_commit"]
    manifest_path = os.path.join(backup_dir, "manifest.json")
    body = gate.read_bytes(manifest_path, "backup manifest")
    man = json.loads(body)
    if man.get("schema") != gate.BACKUP_SCHEMA:
        raise gate.GateRefused("not a current backup manifest")
    exceptions = gate.load_exceptions(exceptions_file)
    checks: Dict[str, Any] = {name: False for name in gate.RESTORE_CHECKS}
    work = tempfile.mkdtemp(prefix="sciphr_restore_")
    subprocess.run(["icacls", work, "/inheritance:r", "/grant:r", os.environ["USERNAME"] + ":(OI)(CI)F"],
                   check=True, capture_output=True)
    cluster = Cluster(pg_bin, work)
    started = False
    try:
        passfile = os.path.join(work, "pass")
        with open(passfile, "w", newline="") as fh:
            fh.write(bk.unprotect_passphrase(os.path.join(backup_dir, "passphrase.dpapi")))
        plain = {}
        for key in ("dump", "roles"):
            path = os.path.join(backup_dir, man[key]["file"])
            if gate._sha_file(path) != man[key]["sha256_encrypted"]:
                raise gate.GateRefused(f"{key} file does not match the manifest")
            plain[key] = bk.decrypt(path, passfile)
            if hashlib.sha256(plain[key]).hexdigest() != man[key]["sha256_plain"]:
                raise gate.GateRefused(f"{key} does not decrypt to the manifest hash")
        os.remove(passfile)
        checks["dump_hash_verified"] = True
        roles_sql = plain["roles"].decode("utf-8")
        if "CREATE ROLE supabase_admin;" in roles_sql:       # bootstrap as it, so GRANTED BY clauses work
            cluster.superuser = "supabase_admin"
            roles_sql = roles_sql.replace("CREATE ROLE supabase_admin;", "")
        cluster.start()
        started = True
        adjustments = restore(cluster, man, plain["dump"], roles_sql)
        details = acceptance(cluster, man, checks, exceptions)
    finally:
        if started:
            cluster.stop()
        shutil.rmtree(work, ignore_errors=True)
    accepted = all(v is True or (k == gate.SKIPPABLE_CHECK and v == "skipped") for k, v in checks.items())
    report = {"schema": gate.RESTORE_SCHEMA, "tool_commit": tool_commit,
              "manifest_sha256": hashlib.sha256(body).hexdigest(),
              "dump_sha256_plain": man["dump"]["sha256_plain"], "dump_sha256_encrypted": man["dump"]["sha256_encrypted"],
              "checks": checks, "accepted": accepted, "adjustments": adjustments,
              "plaintext_copy_deleted": not os.path.exists(work), "completed_utc": bk.utc(), **details}
    with open(os.path.join(backup_dir, "restore_report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Restore a backup locally and record acceptance")
    ap.add_argument("--backup", required=True)
    ap.add_argument("--pg-bin", required=True)
    args = ap.parse_args(argv)
    try:
        report = run_check(backup_dir=args.backup, pg_bin=args.pg_bin)
    except b2s.MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:                                   # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2
    for name, value in report["checks"].items():
        print(f"{value!s:8s} {name}")
    for d in report["platform_deviations"]:
        refs = f" referenced by {d['referenced_by_public']}" if d["referenced_by_public"] else ""
        fires = " [fires on migration DDL]" if d["fires_on_migration"] else ""
        print(f"deviation {d['id']} ({d['change']}){fires}{refs}\n    sha256 {d['sha256']}\n    "
              f"{'excepted' if not d['problem'] else 'NOT EXCEPTED: ' + d['problem']}")
    print("accepted", report["accepted"], "| security differences", report["security_differences"])
    return 0 if report["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
