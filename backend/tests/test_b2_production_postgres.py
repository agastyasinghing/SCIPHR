"""
FTR-01B2-2R: production gate against REAL, DISPOSABLE, LOCAL PostgreSQL over verified TLS.

Needs SCIPHR_TEST_DATABASE_URL (loopback, superuser) and SCIPHR_TEST_CA_FILE (the CA that
signed that server's certificate, SAN IP 127.0.0.1).  Skipped otherwise.  Synthetic data.
"""
import os
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_production as gate  # noqa: E402
from scripts import b2_schema as b2s  # noqa: E402
from scripts import b2_schema_rehearsal as rh  # noqa: E402
from tests.b2_production_helpers import CODE, iso, record, write_files  # noqa: E402

CA = os.environ.get("SCIPHR_TEST_CA_FILE")
pytestmark = pytest.mark.skipif(not (os.environ.get(b2s.ENV_VAR) and CA),
                                reason="needs SCIPHR_TEST_DATABASE_URL and SCIPHR_TEST_CA_FILE (TLS server)")


class Target:
    def __init__(self, url, folder):
        self.url, self.folder, self.n = url, folder, 0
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
        return gate.status(ca_file=CA, environ=self.environ, policy=gate.RehearsalPolicy(), code=CODE)

    def prepare(self, action="up", **changes):
        self.n += 1
        rec = record(self.observed(), action, approval_id=f"test-approval-{self.n:04d}")
        rec.update(changes)
        return rec, write_files(self.folder, rec, tag=str(self.n))

    def run(self, action, kw, confirm=gate.PROJECT_REF, environ=None, ca=CA):
        return gate.migrate(action, **kw, ca_file=ca, confirm=lambda: confirm, environ=environ or self.environ,
                            policy=gate.RehearsalPolicy(), state_dir=str(self.folder / "state"),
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
    assert db.observed()["baseline"] == rec["baseline"]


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
    kw = write_files(db.folder, rec, tag="mismatch")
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
