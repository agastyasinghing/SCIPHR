"""
FTR-01B2-2R: production gate against REAL, DISPOSABLE, LOCAL PostgreSQL over verified TLS.

Needs SCIPHR_TEST_DATABASE_URL (loopback, superuser) and SCIPHR_TEST_CA_FILE (the CA that
signed that server's certificate, SAN IP 127.0.0.1).  Skipped otherwise.  Synthetic data.
"""
import json
import os
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_production as gate  # noqa: E402
from scripts import b2_schema as b2s  # noqa: E402
from scripts import b2_schema_rehearsal as rh  # noqa: E402
from tests.b2_production_helpers import CODE, iso, make_key, record, write_files  # noqa: E402

CA = os.environ.get("SCIPHR_TEST_CA_FILE")
pytestmark = pytest.mark.skipif(not (os.environ.get(b2s.ENV_VAR) and CA),
                                reason="needs SCIPHR_TEST_DATABASE_URL and SCIPHR_TEST_CA_FILE (TLS server)")


class Target:
    def __init__(self, url, folder):
        self.url, self.folder, self.n = url, folder, 0
        self.private, signers = make_key(folder)
        self.policy = gate.RehearsalPolicy(signers)
        self.environ = {gate.ENV_VAR: url}
        self.engine = create_engine(url)

    def sql(self, statement):
        with self.engine.begin() as c:
            c.exec_driver_sql(statement)

    def scalar(self, statement):
        with self.engine.connect() as c:
            v = c.execute(text(statement)).scalar()
            c.rollback()
        return v

    def observed(self):
        out = gate.status(ca_file=CA, environ=self.environ, policy=gate.RehearsalPolicy(), code=CODE)
        if "baseline" in out:                    # what a backup taken now would hold besides the baseline
            with self.engine.connect() as c:
                seen = gate.observe(c, b2s.load_manifest())
                c.rollback()
            self.seen = {"security": seen["security"], "catalog": seen["catalog"]}
        return out

    def prepare(self, action="up", **changes):
        self.n += 1
        rec = record(self.observed(), action, approval_id=f"test-approval-{self.n:04d}")
        rec.update(changes)
        return rec, self.files(rec, str(self.n))

    def files(self, rec, tag, manifest=None):
        return write_files(self.folder, rec, self.private, tag=tag, manifest={**self.seen, **(manifest or {})})

    def run(self, action, kw, confirm=gate.PROJECT_REF, environ=None, ca=CA, state="state"):
        return gate.migrate(action, **kw, ca_file=ca, confirm=lambda: confirm, environ=environ or self.environ,
                            policy=self.policy, state_dir=str(self.folder / state),
                            code_check=lambda: CODE)

    def state(self):
        with self.engine.connect() as c:
            s = b2s.inspect_state(c)["status"]
            c.rollback()
        return s


@pytest.fixture()
def db(tmp_path):
    admin, admin_url = rh.admin_engine()
    name, url = rh.create_disposable_db(admin, admin_url, prefix="sciphr_test")
    url = make_url(url).render_as_string(hide_password=False) if not hasattr(url, "render_as_string") \
        else url.render_as_string(hide_password=False)
    engine = create_engine(url)
    rh.build_legacy_schema(engine)
    rh.seed_synthetic(engine)
    engine.dispose()
    target = Target(url, tmp_path)
    yield target
    target.engine.dispose()
    rh.drop_disposable_db(admin, name)
    admin.dispose()


def test_status_is_read_only_and_reports_the_baseline(db):
    before = db.observed()
    assert before["state"] == "LEGACY" and before["baseline"]["default_guard"]["direct_nextval"] is True
    assert before["endpoint"]["sslmode"] == "verify-full" and len(before["baseline"]["tables"]) == 7
    assert db.observed()["baseline"] == before["baseline"] and db.state() == "LEGACY"


def test_up_then_down_succeed_and_preserve_everything(db):
    rec, kw = db.prepare("up")
    assert db.run("up", kw)["after"] == "APPLIED" and db.state() == "APPLIED"
    after = db.observed()["baseline"]
    assert after["tables"] == rec["baseline"]["tables"] and after["sequences"] == rec["baseline"]["sequences"]
    assert after["b2_rows"] == {"fights": 0, "fighters": 0}
    _, kw = db.prepare("down")
    assert db.run("down", kw)["after"] == "LEGACY" and db.state() == "LEGACY"
    restored, original = db.observed()["baseline"], dict(rec["baseline"])
    # everything returns except the column numbering, which never goes back (that is what stops replay)
    before, now = original.pop("generation"), restored.pop("generation")
    assert restored == original and all(now[t] > before[t] for t in ("fighters", "fights"))


def test_approval_cannot_be_reused(db):
    _, kw = db.prepare("up")
    db.run("up", kw)
    _, down = db.prepare("down")
    db.run("down", down)
    with pytest.raises(gate.GateRefused, match="already been used"):
        db.run("up", kw)
    assert db.state() == "LEGACY"


def test_wrong_typed_project_reference_writes_nothing_and_keeps_the_approval(db):
    _, kw = db.prepare("up")
    with pytest.raises(gate.GateRefused, match="typed"):
        db.run("up", kw, confirm="yes")
    assert db.state() == "LEGACY"
    assert db.run("up", kw)["after"] == "APPLIED"


DRIFT = {
    "row_changed": "UPDATE fighters SET nickname = 'drift' WHERE id = (SELECT min(id) FROM fighters)",
    "row_removed": "DELETE FROM fights WHERE id = (SELECT max(id) FROM fights)",
    "sequence_advanced": "SELECT nextval('public.fights_id_seq')",
    "sequence_is_called": "SELECT setval('public.fights_id_seq', last_value, NOT is_called) FROM public.fights_id_seq",
    "sequence_increment": "ALTER SEQUENCE public.predictions_log_id_seq INCREMENT BY 2",
    "sequence_cache": "ALTER SEQUENCE public.fighters_id_seq CACHE 5",
    "sequence_extra": "CREATE SEQUENCE public.surprise_seq",
    "grant": "GRANT SELECT ON public.fights TO PUBLIC",
    "rls": "ALTER TABLE public.fights ENABLE ROW LEVEL SECURITY",
    "default_acl": "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC",
    "new_index": "CREATE INDEX drift_ix ON public.fights (winner)",
    "unrelated_column": "ALTER TABLE public.events ADD COLUMN drift text",
    "id_default": "ALTER TABLE public.predictions_log ALTER COLUMN id "
                  "SET DEFAULT nextval('public.predictions_log_id_seq'::regclass) + 1000",
    "insert_rule": "CREATE RULE drift AS ON INSERT TO public.predictions_log DO ALSO NOTHING",
}


@pytest.mark.parametrize("name", sorted(DRIFT))
def test_any_drift_after_approval_is_refused_before_the_ddl(db, name):
    _, kw = db.prepare("up")
    db.sql(DRIFT[name])
    with pytest.raises(gate.GateRefused):
        db.run("up", kw)
    assert db.state() == "LEGACY"


@pytest.mark.parametrize("section,key,value", [
    ("database", "oid", 1), ("database", "name", "sciphr_test_other"), ("database", "system_identifier", "1"),
    ("role", "current_user", "someone"), ("role", "session_user", "someone"),
    ("endpoint", "port", 5999), ("endpoint", "ca_sha256", "0" * 64), ("endpoint", "connection_type", "session-pooler"),
])
def test_identity_mismatch_is_refused(db, section, key, value):
    rec, _ = db.prepare("up")
    rec[section][key] = value
    kw = db.files(rec, "mismatch")
    with pytest.raises(gate.GateRefused, match="differs from the approval"):
        db.run("up", kw)
    assert db.state() == "LEGACY"


def test_wrong_ca_is_refused_by_tls_verification(db):
    other = os.environ.get("SCIPHR_TEST_OTHER_CA_FILE")
    if not other:
        pytest.skip("no second CA provided")
    with pytest.raises(gate.GateRefused, match="verified TLS"):
        gate.status(ca_file=other, environ=db.environ, policy=gate.RehearsalPolicy())


def test_hostname_not_in_the_certificate_is_refused(db):
    url = make_url(db.url).set(host="localhost").render_as_string(hide_password=False)
    with pytest.raises(gate.GateRefused, match="verified TLS"):
        gate.status(ca_file=CA, environ={gate.ENV_VAR: url}, policy=gate.RehearsalPolicy())


def test_wrong_state_is_refused(db):
    rec, kw = db.prepare("up")
    with db.engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE public.fights ADD COLUMN source_fight_url text")
    with pytest.raises(gate.GateRefused, match="state is"):
        db.run("up", kw)


def test_lock_timeout_leaves_the_database_unchanged(db):
    _, kw = db.prepare("up")
    with db.engine.connect() as holder:
        holder.execute(text("SELECT count(*) FROM fights"))          # ACCESS SHARE held
        with pytest.raises(Exception, match="lock timeout|LockNotAvailable"):
            db.run("up", kw)
        holder.rollback()
    assert db.state() == "LEGACY"


def test_down_with_data_is_refused_and_there_is_no_override(db):
    _, up = db.prepare("up")
    db.run("up", up)
    _, down = db.prepare("down")                                     # approved while empty
    db.sql("UPDATE public.fights SET source_fight_url = '' WHERE id = (SELECT min(id) FROM fights)")
    with pytest.raises(gate.GateRefused, match="no override"):
        db.run("down", down)
    assert db.state() == "APPLIED"
    assert db.scalar("SELECT count(*) FROM fights WHERE source_fight_url = ''") == 1
    logs = sorted((db.folder / "state" / "records").iterdir())
    assert '"b2_rows"' in logs[-1].read_text()


def _event_trigger(db, body):
    db.sql(f"CREATE FUNCTION public.side_effect() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN {body} END $$")
    db.sql("CREATE EVENT TRIGGER side_effect ON ddl_command_end EXECUTE FUNCTION public.side_effect()")


@pytest.mark.parametrize("body,reason", [
    ("UPDATE public.predictions_log SET winner = 'tampered';", "digests changed"),
    ("PERFORM nextval('public.predictions_log_id_seq');", "sequence record"),
    ("EXECUTE 'GRANT SELECT ON public.events TO PUBLIC';", "security state changed"),
])
def test_postcondition_failure_rolls_the_migration_back(db, body, reason):
    guarded = ("IF current_setting('sciphr.fired', true) IS DISTINCT FROM 'y' AND tg_tag = 'ALTER TABLE' THEN "
               "PERFORM set_config('sciphr.fired', 'y', true); " + body + " END IF;")
    _event_trigger(db, guarded)                     # exists before approval: only the postconditions can catch it
    _, kw = db.prepare("up")
    with pytest.raises(gate.GateRefused, match=reason):
        db.run("up", kw)
    assert db.state() == "LEGACY"
    assert db.scalar("SELECT count(*) FROM predictions_log WHERE winner = 'tampered'") == 0


def test_server_clock_expiry_is_enforced_inside_the_transaction(db, monkeypatch):
    _, kw = db.prepare("up", expires_at=iso(-1))
    monkeypatch.setattr(gate, "check_record", lambda *a: None)          # as if the local clock were behind
    with pytest.raises(gate.GateRefused, match="server clock"):
        db.run("up", kw)
    assert db.state() == "LEGACY"


def test_unknown_commit_outcome_is_reported_as_unknown(db, monkeypatch):
    _, kw = db.prepare("up")
    from sqlalchemy.engine import RootTransaction

    def boom(self):
        raise OSError("connection lost")

    monkeypatch.setattr(RootTransaction, "commit", boom)
    with pytest.raises(gate.CommitUnknown):
        db.run("up", kw)


def test_approval_cannot_be_replayed_from_another_machine_after_a_rollback(db):
    first, up = db.prepare("up")
    db.run("up", up)
    _, down = db.prepare("down")
    db.run("down", down)
    assert db.observed()["baseline"]["catalog_security_sha256"] == first["baseline"]["catalog_security_sha256"]
    with pytest.raises(gate.GateRefused, match="generation"):
        db.run("up", up, state="a-different-machine")              # empty ledger
    assert db.state() == "LEGACY"


def _fail_log_when(monkeypatch, predicate):
    real = gate._write_log

    def fake(log, state_dir):
        if predicate(log["outcome"]):
            raise PermissionError("disk full")
        real(log, state_dir)

    monkeypatch.setattr(gate, "_write_log", fake)


def test_log_failure_after_commit_is_still_a_success(db, monkeypatch, capsys):
    _, kw = db.prepare("up")
    _fail_log_when(monkeypatch, lambda outcome: outcome == "committed")
    result = db.run("up", kw)
    assert result["after"] == "APPLIED" and "COMMITTED" in result["audit_warning"] and db.state() == "APPLIED"
    assert "AUDIT RECORD NOT WRITTEN" in capsys.readouterr().err
    bodies = [p.read_text() for p in (db.folder / "state" / "records").iterdir()]
    assert any("committing - confirm with status" in b for b in bodies)


def test_no_audit_record_before_commit_means_no_migration(db, monkeypatch):
    _, kw = db.prepare("up")
    _fail_log_when(monkeypatch, lambda outcome: outcome.startswith("committing"))
    with pytest.raises(PermissionError):
        db.run("up", kw)
    assert db.state() == "LEGACY"


def test_connection_close_and_dispose_failures_after_commit_are_not_failures(db, monkeypatch):
    from sqlalchemy.engine import Connection, Engine
    _, kw = db.prepare("up")
    real_close = Connection.close

    def close_then_fail(self):
        real_close(self)
        raise OSError("reset by peer")

    def dispose_fails(self, *a, **k):
        raise OSError("reset by peer")

    with monkeypatch.context() as m:
        m.setattr(Connection, "close", close_then_fail)
        m.setattr(Engine, "dispose", dispose_fails)
        assert db.run("up", kw)["after"] == "APPLIED"
    assert db.state() == "APPLIED"


def test_unsigned_or_foreign_signature_changes_nothing(db):
    rec, kw = db.prepare("up")
    stranger, _ = make_key(db.folder, "stranger")
    forged = write_files(db.folder, rec, stranger, tag="forged")
    with pytest.raises(gate.GateRefused, match="does not verify"):
        db.run("up", forged)
    assert db.state() == "LEGACY"


PG_BIN = os.environ.get("SCIPHR_TEST_PG_BIN")


@pytest.mark.skipif(not PG_BIN or os.name != "nt", reason="needs SCIPHR_TEST_PG_BIN (Windows: DPAPI)")
def test_backup_tool_records_freeze_only_when_the_checks_pass(db, tmp_path):
    from scripts import b2_backup as bk

    def run(name, freeze=True):
        db.engine.dispose()
        out = bk.run_backup(ca_file=CA, out_root=str(tmp_path / name), pg_bin=PG_BIN, environ=db.environ,
                            policy=db.policy, freeze=freeze, code_check=lambda: CODE)
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
            return out, json.load(fh)

    out, man = run("clean")
    assert man["schema"] == gate.BACKUP_SCHEMA and man["mode"] == "freeze", man["freeze_checks"]
    assert gate._sha_file(os.path.join(out, man["dump"]["file"])) == man["dump"]["sha256_encrypted"]
    assert man["tables"] == db.observed()["baseline"]["tables"]
    assert run("not_asked", freeze=False)[1]["mode"] == "rehearsal"
    with db.engine.connect() as writer:                               # an open write transaction
        writer.execute(text("UPDATE fighters SET nickname = nickname"))
        raw = bk.run_backup(ca_file=CA, out_root=str(tmp_path / "busy"), pg_bin=PG_BIN, environ=db.environ,
                            policy=db.policy, freeze=True, code_check=lambda: CODE)
        writer.rollback()
    with open(os.path.join(raw, "manifest.json"), encoding="utf-8") as fh:
        busy = json.load(fh)
    assert busy["mode"] == "rehearsal" and busy["freeze_checks"]["no_write_transactions"] is False
    with pytest.raises(gate.GateRefused, match="outside the repository"):
        bk.run_backup(ca_file=CA, out_root=os.path.join(gate.REPO, "x"), pg_bin=PG_BIN, environ=db.environ,
                      policy=db.policy, code_check=lambda: CODE)


STALE = {
    "grant": ("GRANT SELECT ON events TO PUBLIC", "catalog_security_sha256"),
    "index": ("CREATE INDEX zz_events_name ON events (event_name)", "catalog_security_sha256"),
    "added_and_dropped_column": ("ALTER TABLE fighters ADD COLUMN zz int; ALTER TABLE fighters DROP COLUMN zz",
                                 "generation"),
}


@pytest.mark.parametrize("name", sorted(STALE))
def test_a_backup_older_than_a_schema_change_cannot_back_a_new_approval(db, name):
    old, held = db.observed()["baseline"], db.seen
    change, field = STALE[name]
    db.sql(change)
    rec = record(db.observed(), "up")
    assert rec["baseline"]["tables"] == old["tables"] and rec["baseline"]["sequences"] == old["sequences"]
    kw = db.files(rec, name, manifest={**held, "generation": old["generation"],
                                       "default_guard": old["default_guard"],
                                       "insert_inventory": old["insert_inventory"]})
    with pytest.raises(gate.GateRefused, match=f"differs from the backup it cites: .*{field}"):
        db.run("up", kw)
    assert db.state() == "LEGACY"


def test_platform_inventory_sees_schemas_event_triggers_and_references(db):
    db.sql("CREATE SCHEMA auth; CREATE TABLE auth.users (id int); "
           "CREATE FUNCTION auth.noop() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN END'; "
           "CREATE EVENT TRIGGER zz_watch ON ddl_command_end WHEN TAG IN ('ALTER TABLE') EXECUTE FUNCTION auth.noop()")
    with db.engine.connect() as c:
        before = gate.platform_inventory(c)
        c.rollback()
    assert "relation users" in before["schemas"]["auth"][1] and "schemas:auth" not in before["references"]
    assert gate.deviation(before, "event_triggers", "zz_watch")["fires_on_migration"] is True
    db.sql("CREATE FUNCTION public.zz_reads() RETURNS bigint LANGUAGE plpgsql AS "
           "'BEGIN RETURN (SELECT count(*) FROM auth.users); END'")
    with db.engine.connect() as c:
        after = gate.platform_inventory(c)
        c.rollback()
    assert after["references"]["schemas:auth"] == ["routine public.zz_reads()"]


@pytest.fixture
def supabase_like(db):
    """Public roles with no grants, closed function default, and rows the predictor can use."""
    made = []
    with db.engine.begin() as c:
        for role in ("anon", "authenticated"):
            if not c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).first():
                c.execute(text(f"CREATE ROLE {role} NOLOGIN"))
                made.append(role)
        c.execute(text("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"))
        c.execute(text("UPDATE fighters SET latest_features = (latest_features::jsonb - 'nested')::json "
                       "WHERE jsonb_typeof(latest_features::jsonb) = 'object'"))
    yield db
    with db.engine.begin() as c:
        for role in made:
            c.execute(text(f"DROP ROLE {role}"))


def _backup_and_check(db, root, exceptions_file):
    from scripts import b2_backup as bk
    from scripts import b2_restore_check as rc
    db.engine.dispose()
    out = bk.run_backup(ca_file=CA, out_root=str(root), pg_bin=PG_BIN, environ=db.environ,
                        policy=db.policy, freeze=True, code_check=lambda: CODE)
    report = rc.run_check(backup_dir=out, pg_bin=PG_BIN, code_check=lambda: CODE, exceptions_file=exceptions_file)
    return out, report


def _approve(db, tmp_path, out, action, approval_id):
    from tests.b2_production_helpers import sign
    manifest_path, report_path = os.path.join(out, "manifest.json"), os.path.join(out, "restore_report.json")
    with open(manifest_path, encoding="utf-8") as fh:
        man = json.load(fh)
    rec = record(db.observed(), action, approval_id)
    rec["approved_at"] = iso(0)
    rec["evidence"] = {"backup_manifest_sha256": gate._sha_file(manifest_path),
                       "rehearsal_report_sha256": gate._sha_file(report_path)}
    path = tmp_path / f"{approval_id}.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return {"approval_path": str(path), "signature_path": sign(path, db.private), "manifest_path": manifest_path,
            "report_path": report_path, "dump_path": os.path.join(out, man["dump"]["file"])}


@pytest.mark.skipif(not PG_BIN or os.name != "nt", reason="needs SCIPHR_TEST_PG_BIN (Windows: DPAPI)")
def test_real_backup_and_restore_acceptance_authorise_up_and_down(supabase_like, tmp_path):
    db = supabase_like
    # platform-like objects: a recreatable extension, a schema and an event trigger that are not restorable,
    # and a dropped column so that attribute numbers have a gap once the migration is applied
    db.sql("CREATE SCHEMA extensions; CREATE EXTENSION pgcrypto SCHEMA extensions; "
           "CREATE SCHEMA auth; CREATE TABLE auth.users (id int); "
           "CREATE FUNCTION auth.noop() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN END'; "
           "CREATE EVENT TRIGGER zz_watch ON ddl_command_end EXECUTE FUNCTION auth.noop(); "
           "ALTER TABLE fighters ADD COLUMN zz int; ALTER TABLE fighters DROP COLUMN zz; "
           "CREATE PUBLICATION zz_empty_pub")
    empty = tmp_path / "none.json"
    empty.write_text(json.dumps({"schema": gate.EXCEPTIONS_SCHEMA, "exceptions": []}))

    out, report = _backup_and_check(db, tmp_path / "first", str(empty))
    deviations = {d["id"]: d for d in report["platform_deviations"]}
    assert set(deviations) == {"schemas:auth", "event_triggers:zz_watch"}, deviations      # pgcrypto was recreated
    assert report["accepted"] is False
    assert [k for k, v in report["checks"].items() if v is not True] == ["platform_deviations_covered"], report["checks"]
    with pytest.raises(gate.GateRefused, match="acceptance failed: platform_deviations_covered"):
        db.run("up", _approve(db, tmp_path, out, "up", "unexcepted-0001"))
    assert db.state() == "LEGACY"

    excepted = tmp_path / "exceptions.json"
    excepted.write_text(json.dumps({"schema": gate.EXCEPTIONS_SCHEMA, "exceptions": [
        {"id": d["id"], "sha256": d["sha256"], "reason": "test", "verification": "test", "approved_by": "test",
         "acknowledges_migration_ddl": True} for d in deviations.values()]}))
    db.policy.exceptions_file = str(excepted)
    out, report = _backup_and_check(db, tmp_path / "second", str(excepted))
    assert report["accepted"] is True, (report["checks"], report["security_differences"])
    assert report["checks"][gate.SKIPPABLE_CHECK] is True and report["plaintext_copy_deleted"] is True
    assert db.run("up", _approve(db, tmp_path, out, "up", "end-to-end-0001"))["after"] == "APPLIED"

    # the pre-migration backup is stale for a rollback
    with pytest.raises(gate.GateRefused, match="backup of the APPLIED schema"):
        db.run("down", _approve(db, tmp_path, out, "down", "stale-down-0001"))
    after, report = _backup_and_check(db, tmp_path / "applied", str(excepted))
    assert report["accepted"] is True, (report["checks"], report["security_differences"])
    assert db.run("down", _approve(db, tmp_path, after, "down", "end-to-end-down-01"))["after"] == "LEGACY"


@pytest.mark.parametrize("name", ["sciphr-b2-gate", "Supavisor"])
def test_any_other_session_of_the_role_is_seen_whatever_it_calls_itself(db, name):
    from scripts import b2_backup as bk

    def sample(conn):
        with conn.begin():
            return bk.freeze_sample(conn)

    db.engine.dispose()
    sampler = create_engine(db.url, connect_args={"application_name": "Supavisor"})
    other = create_engine(db.url, connect_args={"application_name": name})
    try:
        with sampler.connect() as conn:
            assert sample(conn)["role_sessions"] == []                 # the sampling backend itself is excluded
            with other.connect() as intruder:
                pid = intruder.execute(text("SELECT pg_backend_pid()")).scalar()
                intruder.rollback()                                    # idle, no write, no transaction
                seen = sample(conn)["role_sessions"]
            assert [(s["pid"], s["application_name"]) for s in seen] == [(pid, name)]
    finally:
        other.dispose()
        sampler.dispose()


# --- H12-2C: what the two proposed default-privilege statements do (disposable database only) --------
H12_2C = ("ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
          "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated")
H12_2C_UNDO = ("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO anon, authenticated",
               "ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT EXECUTE ON FUNCTIONS TO PUBLIC")


def test_h12_2c_effects_on_public_other_schemas_existing_functions_and_undo(db):
    roles = ("anon", "authenticated", "service_role")
    with db.engine.connect() as c:                       # everything is rolled back, roles included
        def run(sql):
            return c.exec_driver_sql(sql)

        def can(fn):
            return tuple(c.execute(text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"), {"r": r, "f": fn}).scalar()
                         for r in roles)

        def new(schema, name):
            run(f"CREATE FUNCTION {schema}.{name}() RETURNS int LANGUAGE sql AS 'SELECT 1'")
            return can(f"{schema}.{name}()")

        def defaults():
            return sorted((a, b, k, tuple(sorted(acl.strip("{}").split(",")))) for a, b, k, acl in run(
                "SELECT defaclrole::regrole::text, defaclnamespace::regnamespace::text, defaclobjtype::text, "
                "defaclacl::text FROM pg_default_acl").fetchall())

        for role in roles:
            if not run(f"SELECT 1 FROM pg_roles WHERE rolname = '{role}'").first():
                run(f"CREATE ROLE {role} NOLOGIN")
        run("CREATE SCHEMA zz_other; CREATE SCHEMA zz_granted")
        run("GRANT USAGE ON SCHEMA zz_other, zz_granted TO anon, authenticated, service_role")
        for schema in ("public", "zz_granted"):          # per-schema grants like the platform's
            run(f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA {schema} "
                "GRANT EXECUTE ON FUNCTIONS TO anon, authenticated, service_role")
        assert new("public", "old_f") == (True, True, True)
        before = defaults()
        run("CREATE TEMP TABLE zz_fired (tag text) ON COMMIT DROP; "
            "CREATE FUNCTION zz_other.log() RETURNS event_trigger LANGUAGE plpgsql AS "
            "'BEGIN INSERT INTO zz_fired VALUES (tg_tag); END'; "
            "CREATE EVENT TRIGGER zz_log ON ddl_command_end EXECUTE FUNCTION zz_other.log()")
        run("DELETE FROM zz_fired")

        for statement in H12_2C:
            run(statement)
        # event triggers DO fire on these statements
        assert [r[0] for r in run("SELECT tag FROM zz_fired").fetchall()] == ["ALTER DEFAULT PRIVILEGES"] * 2
        run("DROP EVENT TRIGGER zz_log")

        assert can("public.old_f()") == (True, True, True)              # existing functions are untouched
        assert new("public", "new_f") == (False, False, True)
        assert new("zz_other", "new_f") == (False, False, False)        # GLOBAL effect: no PUBLIC grant anywhere
        assert new("zz_granted", "new_f") == (True, True, True)         # explicit per-schema grants still apply
        for statement in H12_2C_UNDO:
            run(statement)
        assert defaults() == before and new("zz_other", "after_undo") == (True, True, True)
        c.rollback()
