"""FTR-01B2-2R: production gate checks that need no database."""
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_production as gate  # noqa: E402
from tests.b2_production_helpers import CODE, FAKE_OBSERVED, iso, record, write_files  # noqa: E402

REF = gate.PROJECT_REF
DIRECT = f"postgresql://postgres:pw@db.{REF}.supabase.co:5432/postgres"
POOLER = f"postgresql://postgres.{REF}:pw@aws-1-us-west-2.pooler.supabase.com:5432/postgres"


@pytest.fixture()
def ca(tmp_path):
    p = tmp_path / "ca.pem"
    p.write_text("not a real certificate; never used to connect here\n")
    return str(p)


@pytest.mark.parametrize("url,kind", [(DIRECT, "direct"), (POOLER, "session-pooler")])
def test_project_endpoints_are_accepted_and_forced_to_verify_full(ca, url, kind):
    engine, endpoint = gate.build_engine({gate.ENV_VAR: url}, ca, gate.ProductionPolicy())
    assert endpoint["connection_type"] == kind and endpoint["sslmode"] == "verify-full"
    assert engine.url.query["sslmode"] == "verify-full"


@pytest.mark.parametrize("url", [
    POOLER.replace(":5432", ":6543"),                                    # transaction pooler
    DIRECT.replace(":5432", ""),                                         # implicit port
    DIRECT.replace(REF, "someotherproject"),
    POOLER.replace("postgres." + REF, "postgres.someotherproject"),
    POOLER.replace(".pooler.supabase.com", ".pooler.supabase.com.evil.test"),
    DIRECT + "?sslmode=disable",
    DIRECT + "?host=127.0.0.1",
    DIRECT.replace("/postgres", "/other"),
    f"postgresql://postgres:pw@127.0.0.1:5432/postgres",
    "sqlite:///x.db",
])
def test_other_targets_are_refused(ca, url):
    with pytest.raises(gate.GateRefused):
        gate.build_engine({gate.ENV_VAR: url}, ca, gate.ProductionPolicy())


def test_database_url_is_never_used_and_libpq_environment_is_refused(ca):
    with pytest.raises(gate.GateRefused, match="is not set"):
        gate.build_engine({"DATABASE_URL": DIRECT}, ca, gate.ProductionPolicy())
    for var in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE", "PGSSLMODE"):
        with pytest.raises(gate.GateRefused, match=var):
            gate.build_engine({gate.ENV_VAR: DIRECT, var: "x"}, ca, gate.ProductionPolicy())
    with pytest.raises(gate.GateRefused, match="CA certificate"):
        gate.build_engine({gate.ENV_VAR: DIRECT}, None, gate.ProductionPolicy())


def test_rehearsal_policy_cannot_reach_a_remote_server(ca):
    for url in (DIRECT, POOLER, "postgresql://u:p@10.0.0.5:5432/sciphr_test_x",
                "postgresql://u:p@127.0.0.1:5432/postgres"):
        with pytest.raises(gate.b2s.TargetRefused):
            gate.build_engine({gate.ENV_VAR: url}, ca, gate.RehearsalPolicy())


def test_template_leaves_every_authority_field_blank_and_is_refused(tmp_path):
    rec = gate.template({**FAKE_OBSERVED, "code": CODE}, "up")
    assert [rec[k] for k in ("approval_id", "approver", "approved_at", "expires_at", "window_start", "window_end")] == [""] * 6
    with pytest.raises(gate.GateRefused):
        gate.check_record(rec, "up", CODE, gate._now())


def _good(action="up"):
    obs = copy.deepcopy(FAKE_OBSERVED)
    if action == "down":
        obs["baseline"].update(state="APPLIED", b2_rows={"fights": 0, "fighters": 0})
    rec = record(obs, action)
    rec["evidence"] = {"backup_manifest_sha256": "", "rehearsal_report_sha256": ""}
    return rec


@pytest.mark.parametrize("change", [
    {"approval_type": "H12-5a"}, {"action": "down"}, {"approver": "  "}, {"approval_id": "short"},
    {"approval_id": "../../escape-this"}, {"project": "other"}, {"approved_at": iso(60)}, {"expires_at": iso(-1)},
    {"window_start": iso(10)}, {"window_end": iso(-1)}, {"expires_at": "tomorrow"}, {"expires_at": "2099-01-01T00:00:00"},
    {"schema": "x"},
])
def test_record_refusals(change):
    rec = _good()
    gate.check_record(rec, "up", CODE, gate._now())
    rec.update(change)
    with pytest.raises(gate.GateRefused):
        gate.check_record(rec, "up", CODE, gate._now())


@pytest.mark.parametrize("path,value", [
    (("code", "gate_commit"), "1" * 40), (("code", "up_sha256"), "0" * 64), (("endpoint", "sslmode"), "require"),
    (("baseline", "state"), "APPLIED"), (("baseline", "default_guard"), {"direct_nextval": False}),
])
def test_nested_record_refusals(path, value):
    rec = _good()
    rec[path[0]][path[1]] = value
    with pytest.raises(gate.GateRefused):
        gate.check_record(rec, "up", CODE, gate._now())


def test_down_record_with_populated_rows_is_refused_and_no_override_field_exists(tmp_path):
    rec = _good("down")
    gate.check_record(rec, "down", CODE, gate._now())
    rec["baseline"]["b2_rows"] = {"fights": 1, "fighters": 0}
    with pytest.raises(gate.GateRefused, match="zero populated"):
        gate.check_record(rec, "down", CODE, gate._now())
    for section in (None, "baseline"):
        bad = _good("down")
        (bad if section is None else bad[section])["allow_data_loss"] = True
        p = tmp_path / "r.json"
        p.write_text(json.dumps(bad))
        with pytest.raises(gate.GateRefused, match="unknown"):
            gate.load_record(str(p))


def test_missing_field_and_unreadable_record_are_refused(tmp_path):
    rec = _good()
    del rec["evidence"]
    p = tmp_path / "r.json"
    p.write_text(json.dumps(rec))
    with pytest.raises(gate.GateRefused, match="missing"):
        gate.load_record(str(p))
    p.write_text("{")
    with pytest.raises(gate.GateRefused, match="unreadable"):
        gate.load_record(str(p))


def test_evidence_must_match_hashes_baseline_and_not_be_a_rehearsal(tmp_path):
    rec = _good()
    kw = write_files(tmp_path, rec)
    policy = gate.ProductionPolicy()
    gate.check_evidence(rec, "up", kw["manifest_path"], kw["report_path"], policy)
    with pytest.raises(gate.GateRefused, match="not found"):
        gate.check_evidence(rec, "up", kw["manifest_path"], str(tmp_path / "none"), policy)
    (tmp_path / "report_a.md").write_text("changed")
    with pytest.raises(gate.GateRefused, match="rehearsal report"):
        gate.check_evidence(rec, "up", kw["manifest_path"], kw["report_path"], policy)

    other = write_files(tmp_path, rec, tag="b")
    rec["baseline"]["tables"] = {"fights": {"count": 2, "digest": "d"}}
    with pytest.raises(gate.GateRefused, match="differs from the backup"):
        gate.check_evidence(rec, "up", other["manifest_path"], other["report_path"], policy)

    reh = write_files(tmp_path, rec, label="REHEARSAL backup: no freeze", tag="c")
    with pytest.raises(gate.GateRefused, match="rehearsal without a write freeze"):
        gate.check_evidence(rec, "up", reh["manifest_path"], reh["report_path"], policy)
    gate.check_evidence(rec, "up", reh["manifest_path"], reh["report_path"], gate.RehearsalPolicy())


def test_approval_identifier_is_single_use(tmp_path):
    gate.claim_approval("test-approval-0001", str(tmp_path))
    with pytest.raises(gate.GateRefused, match="already been used"):
        gate.claim_approval("test-approval-0001", str(tmp_path))


def test_code_identity_refuses_dirty_or_drifted_code(monkeypatch):
    answers = {"status": "", "diff": "", "rev-parse": "f" * 40}
    monkeypatch.setattr(gate, "_git", lambda *a: answers[a[0]])
    assert gate.code_identity()["gate_commit"] == "f" * 40
    answers["status"] = " M backend/scripts/b2_production.py"
    with pytest.raises(gate.GateRefused, match="uncommitted"):
        gate.code_identity()
    answers.update(status="", diff="backend/scripts/b2_schema.py")
    with pytest.raises(gate.GateRefused, match="differs from approved commit"):
        gate.code_identity()


def test_command_line_defaults_to_status_and_has_no_override(monkeypatch, capsys):
    monkeypatch.delenv(gate.ENV_VAR, raising=False)
    for var in [k for k in os.environ if k.upper().startswith("PG")]:
        monkeypatch.delenv(var)
    assert gate.main([]) == 1
    assert "is not set" in capsys.readouterr().err
    assert gate.main(["up"]) == 1
    assert "--approval" in capsys.readouterr().err
    for flag in ("--allow-data-loss", "--force", "--yes", "--policy", "--confirm-project"):
        with pytest.raises(SystemExit):
            gate.main(["down", flag])


def test_refusals_are_recorded_without_connection_details(tmp_path):
    rec = _good()
    rec["expires_at"] = iso(-1)
    kw = write_files(tmp_path, rec)
    with pytest.raises(gate.GateRefused):
        gate.migrate("up", **kw, ca_file="x", confirm=lambda: REF, environ={gate.ENV_VAR: DIRECT},
                     state_dir=str(tmp_path / "state"), code_check=lambda: CODE)
    logs = list((tmp_path / "state" / "records").iterdir())
    body = logs[0].read_text()
    assert len(logs) == 1 and '"outcome": "refused"' in body and "expired" in body
    assert "pw@" not in body and "supabase.co" not in body
    assert not (tmp_path / "state" / "used").exists()
