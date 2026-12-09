"""FTR-01B2-2R: production gate checks that need no database."""
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_production as gate  # noqa: E402
from tests.b2_production_helpers import (CODE, EMPTY_PLATFORM, FAKE_CATALOG, FAKE_OBSERVED, FAKE_SECURITY,  # noqa: E402
                                         SIGNER, iso, make_key, record, sign, write_files)

REF = gate.PROJECT_REF

@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    folder = tmp_path_factory.mktemp("keys")
    private, signers = make_key(folder, "approver")
    other, _ = make_key(folder, "stranger")
    return {"private": private, "signers": signers, "other": other}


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
            gate.parse_record(p.read_bytes())


def test_missing_field_and_unreadable_record_are_refused(tmp_path):
    rec = _good()
    del rec["evidence"]
    p = tmp_path / "r.json"
    p.write_text(json.dumps(rec))
    with pytest.raises(gate.GateRefused, match="missing"):
        gate.parse_record(p.read_bytes())
    for junk in (b"{", b"[1]", b"\xff"):
        with pytest.raises(gate.GateRefused, match="unreadable"):
            gate.parse_record(junk)


def _check(rec, kw, policy=None, code=CODE, action="up"):
    gate.check_evidence(rec, action, kw["manifest_path"], kw["report_path"], kw["dump_path"],
                        policy or gate.ProductionPolicy(), code)


def _verify(kw, keys, signer=SIGNER, signers=None, signature=None):
    with open(kw["approval_path"], "rb") as fh:
        body = fh.read()
    gate.verify_signature(body, signature or kw["signature_path"], signer, signers or keys["signers"])


def test_only_the_configured_key_can_authorise(tmp_path, keys):
    kw = write_files(tmp_path, _good(), keys["private"])
    _verify(kw, keys)
    with pytest.raises(gate.GateRefused, match="not signed"):
        _verify(kw, keys, signature=str(tmp_path / "none.sig"))
    with pytest.raises(gate.GateRefused, match="does not verify"):
        _verify(kw, keys, signer="someone@else")
    path = kw["approval_path"]
    sign(path, keys["other"])                                            # a key that is not listed
    with pytest.raises(gate.GateRefused, match="does not verify"):
        _verify(kw, keys)
    sign(path, keys["private"], namespace="file")                        # signed for another purpose
    with pytest.raises(gate.GateRefused, match="does not verify"):
        _verify(kw, keys)
    sign(path, keys["private"])
    with open(path, "ab") as fh:                                         # edited after signing
        fh.write(b" ")
    with pytest.raises(gate.GateRefused, match="does not verify"):
        _verify(kw, keys)
    (tmp_path / "forged.sig").write_text("-----BEGIN SSH SIGNATURE-----\nZm9yZ2Vk\n-----END SSH SIGNATURE-----\n")
    with pytest.raises(gate.GateRefused, match="does not verify"):
        _verify(kw, keys, signature=str(tmp_path / "forged.sig"))


def test_committed_signers_file_is_empty_so_every_production_write_is_refused(tmp_path, keys):
    assert gate.ProductionPolicy().signers_file == gate.SIGNERS_FILE
    kw = write_files(tmp_path, _good(), keys["private"])
    with pytest.raises(gate.GateRefused, match="no approval authority key"):
        gate.migrate("up", **kw, ca_file="x", confirm=lambda: REF, environ={gate.ENV_VAR: DIRECT},
                     state_dir=str(tmp_path / "state"), code_check=lambda: CODE)


def test_complete_evidence_is_accepted_and_a_skipped_write_path_too(tmp_path, keys):
    rec = _good()
    _check(rec, write_files(tmp_path, rec, keys["private"]))
    checks = {n: True for n in gate.RESTORE_CHECKS}
    checks[gate.SKIPPABLE_CHECK] = "skipped"
    _check(rec, write_files(tmp_path, rec, keys["private"], tag="s", report={"checks": checks}))


@pytest.mark.parametrize("text", ["rehearsal passed\n", '{"accepted": true}', "[]",
                                  '{"schema": "sciphr-b2-restore-2", "accepted": true}'])
def test_a_fabricated_one_line_report_is_refused(tmp_path, keys, text):
    rec = _good()
    kw = write_files(tmp_path, rec, keys["private"], report_text=text)
    with pytest.raises(gate.GateRefused):
        _check(rec, kw)


def _checks(**changes):
    out = {n: True for n in gate.RESTORE_CHECKS}
    out.update(changes)
    return out


@pytest.mark.parametrize("override,reason", [
    ({"report": {"checks": _checks(security_state_equal=False)}}, "acceptance failed: security_state_equal"),
    ({"report": {"checks": _checks(counts_and_digests_equal="skipped")}}, "acceptance failed"),
    ({"report": {"checks": _checks(app_smoke_legacy="true")}}, "acceptance failed"),
    ({"report": {"checks": {"counts_and_digests_equal": True}}}, "every acceptance check"),
    ({"report": {"accepted": False}}, "does not record acceptance"),
    ({"report": {"manifest_sha256": "0" * 64}}, "another manifest"),
    ({"report": {"dump_sha256_plain": "0" * 64}}, "another dump"),
    ({"report": {"sequences_S2": {"columns": [], "rows": []}}}, "S2"),
    ({"report": {"tables_restored": {}}}, "restored counts"),
    ({"report": {"tool_commit": "1" * 40}}, "restore check was run by different code"),
    ({"report": {"completed_utc": iso(60)}}, "order must be"),
    ({"manifest": {"tool_commit": "1" * 40}}, "backup was made by different code"),
    ({"manifest": {"project": "other"}}, "different project"),
    ({"manifest": {"database": {"name": "postgres", "oid": 6, "system_identifier": None}}}, "different database"),
    ({"manifest": {"snapshot_id": ""}}, "snapshot"),
    ({"manifest": {"sequences_S1": {"columns": ["sequence"], "rows": []}}}, "S0/S1"),
    ({"manifest": {"tables_after_dump": {}}}, "tables changed during"),
    ({"manifest": {"mode": "rehearsal"}}, "without a write freeze"),
    ({"manifest": {"freeze_checks": {n: n != "write_counters_unchanged" for n in gate.FREEZE_CHECKS}}}, "freeze checks"),
    ({"manifest": {"freeze_checks": {}}}, "freeze checks"),
    ({"manifest": {"state": "APPLIED"}}, "LEGACY"),
])
def test_evidence_refusals(tmp_path, keys, override, reason):
    rec = _good()
    kw = write_files(tmp_path, rec, keys["private"], **override)
    with pytest.raises(gate.GateRefused, match=reason):
        _check(rec, kw)


def test_evidence_is_bound_to_the_actual_dump_and_the_approved_hashes(tmp_path, keys):
    rec = _good()
    kw = write_files(tmp_path, rec, keys["private"])
    with pytest.raises(gate.GateRefused, match="dump file not found"):
        _check(rec, {**kw, "dump_path": str(tmp_path / "none")})
    with open(kw["dump_path"], "ab") as fh:
        fh.write(b"x")
    with pytest.raises(gate.GateRefused, match="not the one the manifest describes"):
        _check(rec, kw)
    other = write_files(tmp_path, rec, keys["private"], tag="b")
    with open(other["report_path"], "a") as fh:
        fh.write(" ")
    with pytest.raises(gate.GateRefused, match="approved SHA-256"):
        _check(rec, other)
    third = write_files(tmp_path, rec, keys["private"], tag="c")
    rec["baseline"]["tables"] = {}
    with pytest.raises(gate.GateRefused, match="differs from the backup"):
        _check(rec, third)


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
    assert "--signature" in capsys.readouterr().err
    for flag in ("--allow-data-loss", "--force", "--yes", "--policy", "--confirm-project"):
        with pytest.raises(SystemExit):
            gate.main(["down", flag])


def _expired(tmp_path, keys):
    rec = _good()
    rec["expires_at"] = iso(-1)
    return write_files(tmp_path, rec, keys["private"])


def _migrate_expired(tmp_path, keys, kw):
    gate.migrate("up", **kw, ca_file="x", confirm=lambda: REF, environ={gate.ENV_VAR: DIRECT},
                 policy=gate.RehearsalPolicy(keys["signers"]), state_dir=str(tmp_path / "state"), code_check=lambda: CODE)


def test_refusals_are_recorded_without_connection_details(tmp_path, keys):
    kw = _expired(tmp_path, keys)
    with pytest.raises(gate.GateRefused, match="expired"):
        _migrate_expired(tmp_path, keys, kw)
    logs = list((tmp_path / "state" / "records").iterdir())
    body = logs[0].read_text()
    assert len(logs) == 1 and '"outcome": "refused"' in body and "expired" in body
    assert "pw@" not in body and "supabase.co" not in body
    assert not (tmp_path / "state" / "used").exists()


def test_a_failing_log_does_not_hide_a_refusal(tmp_path, keys, monkeypatch, capsys):
    kw = _expired(tmp_path, keys)

    def broken(*a):
        raise PermissionError("disk")

    monkeypatch.setattr(gate, "_write_log", broken)
    with pytest.raises(gate.GateRefused, match="expired"):
        _migrate_expired(tmp_path, keys, kw)
    assert "AUDIT RECORD NOT WRITTEN" in capsys.readouterr().err


def test_command_line_reports_a_commit_as_success_even_if_output_fails(monkeypatch):
    monkeypatch.setattr(gate, "migrate", lambda *a, **k: {"after": "APPLIED", "audit_warning": "log failed"})
    args = ["up", "--approval", "a", "--signature", "s", "--backup-manifest", "m", "--dump", "d", "--restore-report", "r"]
    assert gate.main(args) == 0

    class Closed:
        def write(self, *a):
            raise BrokenPipeError()

        def flush(self):
            raise BrokenPipeError()

    monkeypatch.setattr(sys, "stdout", Closed())
    monkeypatch.setattr(sys, "stderr", Closed())
    assert gate.main(args) == 0


@pytest.mark.parametrize("override,field", [
    ({"security": {"relations": [["fights", "r", "postgres", False, False, None, None]]}}, "catalog_security_sha256"),
    ({"catalog": {**FAKE_CATALOG, "indexes": [["fights", "extra", "CREATE INDEX", True]]}}, "catalog_security_sha256"),
    ({"generation": {"fights": 8, "fighters": 32}}, "generation"),
    ({"default_guard": {"direct_nextval": True, "sequence_oid": 9}}, "default_guard"),
    ({"insert_inventory": [{"kind": "trigger"}]}, "insert_inventory"),
])
def test_stale_backup_with_unchanged_rows_and_sequences_is_refused(tmp_path, keys, override, field):
    rec = _good()
    kw = write_files(tmp_path, rec, keys["private"], manifest=override)
    with pytest.raises(gate.GateRefused, match=f"differs from the backup it cites: {field}$"):
        _check(rec, kw)


def test_complete_sequence_state_is_bound_not_only_its_values(tmp_path, keys):
    rec = _good()
    changed = {"columns": ["sequence"], "rows": [["public.fights_id_seq"], ["public.extra_seq"]]}
    kw = write_files(tmp_path, rec, keys["private"], manifest={"sequences_S0": changed, "sequences_S1": changed})
    with pytest.raises(gate.GateRefused, match="cites: sequences$"):
        _check(rec, kw)


def test_rollback_needs_a_backup_of_the_applied_state(tmp_path, keys):
    observed = {**FAKE_OBSERVED, "baseline": {**FAKE_OBSERVED["baseline"], "state": "APPLIED",
                                              "b2_rows": {"fights": 0, "fighters": 0}}}
    rec = record(observed, "down")
    _check(rec, write_files(tmp_path, rec, keys["private"]), action="down")
    pre = write_files(tmp_path, rec, keys["private"], tag="pre", manifest={"state": "LEGACY"})
    with pytest.raises(gate.GateRefused, match="backup of the APPLIED schema"):
        _check(rec, pre, action="down")


def _platform():
    return {**EMPTY_PLATFORM, "schemas": {"auth": ["owner", ["relation users"]]},
            "event_triggers": {"watch": ["ddl_command_end", "O", None, "auth.f()", "abc"]},
            "extensions": {"vault": ["1.0", "vault"]}, "server": {"major": 17}, "references": {}}


def _exception(dev, **changes):
    return {"id": dev["id"], "sha256": dev["sha256"], "reason": "r", "verification": "v", "approved_by": "a",
            "acknowledges_migration_ddl": True, **changes}


def _exceptions_file(tmp_path, entries, name="exceptions.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"schema": gate.EXCEPTIONS_SCHEMA, "exceptions": entries}))
    return str(path)


def test_only_a_complete_exception_for_the_exact_definition_counts():
    p = _platform()
    dev = gate.deviation(p, "event_triggers", "watch")
    assert dev["fires_on_migration"] is True
    assert gate.exception_problem(dev, {dev["id"]: _exception(dev)}) is None
    for bad, why in (({}, "no documented"),
                     ({dev["id"]: _exception(dev, sha256="0" * 64)}, "different definition"),
                     ({dev["id"]: _exception(dev, verification=" ")}, "lacks"),
                     ({dev["id"]: _exception(dev, acknowledges_migration_ddl=False)}, "fires on migration")):
        assert why in gate.exception_problem(dev, bad)
    p["references"] = {"schemas:auth": ["routine public.f()"]}
    used = gate.deviation(p, "schemas", "auth")
    assert "refer to it" in gate.exception_problem(used, {used["id"]: _exception(used)})
    major = gate.deviation(p, "server", "major")
    assert "cannot be excepted" in gate.exception_problem(major, {major["id"]: _exception(major)})


def test_event_trigger_tags_decide_whether_it_fires_on_the_migration():
    def fires(*item):
        p = {**EMPTY_PLATFORM, "event_triggers": {"t": [*item, "f()", "x"]}}
        return gate.deviation(p, "event_triggers", "t")["fires_on_migration"]

    assert fires("ddl_command_end", "O", ["ALTER TABLE"]) and fires("sql_drop", "O", None)
    assert not fires("ddl_command_end", "O", ["CREATE EXTENSION"])
    assert not fires("ddl_command_end", "D", None) and not fires("login", "O", None)


def test_gate_refuses_unexcepted_omitted_or_misdescribed_deviations(tmp_path, keys):
    p = _platform()
    devs = [gate.deviation(p, "event_triggers", "watch"), gate.deviation(p, "schemas", "auth")]
    listed = [{k: d[k] for k in ("kind", "name", "sha256")} for d in devs]
    full = gate.RehearsalPolicy(keys["signers"], _exceptions_file(tmp_path, [_exception(d) for d in devs]))
    rec = _good()

    def files(tag, deviations):
        return write_files(tmp_path, rec, keys["private"], tag=tag, manifest={"platform": p},
                           report={"platform_deviations": deviations})

    _check(rec, files("ok", listed), policy=full)
    with pytest.raises(gate.GateRefused, match="not excepted: no documented exception"):
        _check(rec, files("none", listed))                           # the committed list covers no 'watch' trigger
    with pytest.raises(gate.GateRefused, match="omits event triggers: watch"):
        _check(rec, files("omit", listed[1:]), policy=full)
    with pytest.raises(gate.GateRefused, match="misdescribes"):
        _check(rec, files("lie", [{**listed[0], "sha256": "0" * 64}]), policy=full)


# The 39 owner-approved H12-6c exceptions (review of backup 20261209T003836604305Z).  A change to the
# committed file needs a new review and a matching change here.
APPROVED_EXCEPTIONS = {
    "database:locale":
        "3320a7b209f100bb96ff0c7c3b735c334774678405d42082c536da1f0167ac4a",
    "database_settings:-:app.settings.jwt_exp":
        "7bfe87018647585560a51039b8e81bb0bc3c6ebdd80a2a405f6b44f800395650",
    "default_acl:postgres:storage:S":
        "e1663aff0d824a2bb8f7014de4d3cfb7128327d97130fc8cb4e73f272b526c72",
    "default_acl:postgres:storage:f":
        "be8b6266566ac2b59dd5451b97e8e7d54704bbfa6b11e63591ead55a5bc9e31c",
    "default_acl:postgres:storage:r":
        "ed09b2bd33dfdfcb340b0659734924040a46a644db4ca0cff912f480db3d75a3",
    "default_acl:supabase_admin:extensions:S":
        "eae92865f8095346b8d4ff34e8f9950864122bde57533220560a2b114f81cf4a",
    "default_acl:supabase_admin:extensions:f":
        "b9f5281c01fa6770f581c5f2336f340b2bfa899f2358b26bbb695c0c42cc4fa1",
    "default_acl:supabase_admin:extensions:r":
        "ccdd3a8eaa217e9bbf0879eb3c489be4a5865a71bd9b9c427264048a62e8faf2",
    "default_acl:supabase_admin:graphql:S":
        "5ebc5153442ecf1bec5cd26e90e7fe5340c2d3f1f5f608e3fc4898c02fe47bdd",
    "default_acl:supabase_admin:graphql:f":
        "988e9c75e1e3ae73dd1b9d911153ca4f3a37354f0f8da389a831951082a0ab9b",
    "default_acl:supabase_admin:graphql:r":
        "4914b6357631043d821960631b7fdd85c1d73f6baeec2e3ee495e0c6de55a888",
    "default_acl:supabase_admin:graphql_public:S":
        "b42e745a32cac3e8c545668406ed2377c504a4c6ba77572e8728660957721135",
    "default_acl:supabase_admin:graphql_public:f":
        "035bbceb81ccc6c37621b988e2f387c3b19f9f6d25ee6304033a45091c15f7b6",
    "default_acl:supabase_admin:graphql_public:r":
        "6103e7a05801597674648dfc16c43d1f2204824ce35730af630838ed70729344",
    "default_acl:supabase_admin:realtime:S":
        "c8152b28c6c3b892bf7a324de4a9d507d06cb0d5012877c20547275261c616bd",
    "default_acl:supabase_admin:realtime:f":
        "220afce14e0348040ebd9e3cabc4d4e242dd88fcc1d51fa534dc575134024311",
    "default_acl:supabase_admin:realtime:r":
        "05e73be3419cc2b33915fb49e12f7fd8550f8489d1069e22a57e7dfbd6dbfa93",
    "default_acl:supabase_auth_admin:auth:S":
        "1ddcb94c30a422b6b4cf1dd37ae79b41755ca274571cc60bc3bf87db8e770cc2",
    "default_acl:supabase_auth_admin:auth:f":
        "11499b81f14e7dcdffab391d5a4b55f97b07db04fab57866e19dd0604d6f4030",
    "default_acl:supabase_auth_admin:auth:r":
        "7c0eb421874cc71684e715a4e793b5441bf71083ee7c000b969904ce490b9c0b",
    "event_triggers:graphql_watch_ddl":
        "2bb41507e018ac2500b49d28519f2befb6c405ebd910c0fc9375e3b41595606f",
    "event_triggers:graphql_watch_drop":
        "2954f23fbc66efd321a5f93664c5999786b9d6b684b9d432bbe532aab40766c0",
    "event_triggers:issue_graphql_placeholder":
        "ad5bf51dcbf62d875995809fc6cc83374ed96aa8b84b934911d79944028d5ce0",
    "event_triggers:issue_pg_cron_access":
        "0ec836ca5652f2609ce12f36887ba9d60a5d8ef5aef6e5436610cc478ecceaa5",
    "event_triggers:issue_pg_graphql_access":
        "25b45bab74b31b89d3babf8e8dbbecd9b71a86cd59e536247002cc0038fb47d2",
    "event_triggers:issue_pg_net_access":
        "57a4ff9c6fa680540be872ae805cf1a89eefb4bfb6ada9b3a052aff8a33bd3b3",
    "event_triggers:pgrst_ddl_watch":
        "8daf112cdf9340884a59441719ccec86ff2a466289f844634e785c410d56cd10",
    "event_triggers:pgrst_drop_watch":
        "b527bba5963f915619b9dd2db146da5ed0ddbcc1bbdc3d2f930f4e712d1806f8",
    "extensions:pg_graphql":
        "4145aefc1a0d794b3a8e331cdfb7dd2c87c87de57fc819fb3b209aa4bc815ffc",
    "extensions:supabase_vault":
        "f80260367d04bf3853f1a99eb3ae13b31c01192c84b5b29af5d5a71c246bc016",
    "role_settings:authenticator:session_preload_libraries":
        "a09e50607d428315ef2a5987037655c5d6c08d1c64e2d2cac1caf32fbefa2015",
    "schemas:auth":
        "d209da26a42b1becefb4f4568c6141d6c198c55f815cd732816699d4ae4d751b",
    "schemas:extensions":
        "7cc3eb5a6664aa47e9a7a084a8cdd2862e441fc735100f4ae61f1946346be0e4",
    "schemas:graphql":
        "2297de09d82d5df8b2d960f97c982ff46e1a9bbf461603ce26ca19cfc9b5d92c",
    "schemas:graphql_public":
        "9ff63bb69827f13818e970c7cddad343059a1817c02efb9681c5b42e31f5dd05",
    "schemas:pgbouncer":
        "9b257f1bee6f32e391bc2a48ac5014a41dbf76eadd5729635f155040e69b5508",
    "schemas:realtime":
        "9439bdf390575b979e19c6c4d03a3b51ddbbc98c580512c9ee8802d5e2a3a4f4",
    "schemas:storage":
        "bda03b4c7cee221404a2c7d525fa24412250a461b4556265eca7ca322c3f22d7",
    "schemas:vault":
        "f83bdd9e8f2daab89c96004ee906d8d21077398888889cb3998888aeebfd8c1c",
}
APPROVED_TRIGGER_ACKS = {"event_triggers:graphql_watch_ddl", "event_triggers:graphql_watch_drop",
                         "event_triggers:pgrst_ddl_watch", "event_triggers:pgrst_drop_watch"}


def _committed_entries():
    with open(gate.ProductionPolicy().exceptions_file, encoding="utf-8") as fh:
        return json.load(fh)["exceptions"]


def _approved_dev(ident):
    return {"id": ident, "kind": ident.split(":", 1)[0], "sha256": APPROVED_EXCEPTIONS[ident],
            "referenced_by_public": [], "fires_on_migration": ident in APPROVED_TRIGGER_ACKS}


def test_committed_exception_list_is_exactly_the_reviewed_one():
    entries = _committed_entries()
    assert len(entries) == len(APPROVED_EXCEPTIONS) == 39
    assert {e["id"]: e["sha256"] for e in entries} == APPROVED_EXCEPTIONS
    loaded = gate.load_exceptions(gate.ProductionPolicy().exceptions_file)
    assert set(loaded) == set(APPROVED_EXCEPTIONS)
    for ident, entry in loaded.items():
        for field in ("reason", "verification", "approved_by"):
            assert isinstance(entry.get(field), str) and entry[field].strip(), (ident, field)
        assert gate.exception_problem(_approved_dev(ident), loaded) is None, ident
    # exactly the four triggers carry the acknowledgement, as a real boolean, and nothing else has the key
    assert {i: e["acknowledges_migration_ddl"] for i, e in loaded.items()
            if "acknowledges_migration_ddl" in e} == dict.fromkeys(APPROVED_TRIGGER_ACKS, True)
    assert all(loaded[i]["acknowledges_migration_ddl"] is True for i in APPROVED_TRIGGER_ACKS)


@pytest.mark.parametrize("ident", sorted(APPROVED_EXCEPTIONS))
def test_a_tampered_copy_of_an_approved_exception_does_not_count(ident):
    dev, good = _approved_dev(ident), next(e for e in _committed_entries() if e["id"] == ident)
    without = lambda field: {k: v for k, v in good.items() if k != field}

    def problem(entry):
        return gate.exception_problem(dev, {ident: entry})

    assert problem(good) is None
    assert "no documented exception" in gate.exception_problem(dev, {})
    wrong = ("0" if good["sha256"][0] != "0" else "1") + good["sha256"][1:]
    for entry in ({**good, "sha256": wrong}, {**good, "sha256": ""}, without("sha256")):
        assert "different definition" in problem(entry)
    # the same approval does not carry over to a changed production definition
    assert "different definition" in gate.exception_problem({**dev, "sha256": wrong}, {ident: good})
    for field in ("approved_by", "reason", "verification"):
        for entry in (without(field), {**good, field: ""}, {**good, field: "   "}, {**good, field: None}):
            assert "lacks" in problem(entry), field
    if ident in APPROVED_TRIGGER_ACKS:
        for entry in (without("acknowledges_migration_ddl"), {**good, "acknowledges_migration_ddl": False},
                      {**good, "acknowledges_migration_ddl": "true"}, {**good, "acknowledges_migration_ddl": 1}):
            assert "fires on migration" in problem(entry)


def test_a_malformed_exception_file_is_refused(tmp_path):
    entries = _committed_entries()
    schema = gate.EXCEPTIONS_SCHEMA
    bodies = ["{}", "[]", "x", "", json.dumps({"schema": schema, "exceptions": [{}]}),
              json.dumps({"schema": "something-else", "exceptions": entries}),
              json.dumps({"schema": schema}), json.dumps({"exceptions": entries}),
              json.dumps({"schema": schema, "exceptions": None}),
              json.dumps({"schema": schema, "exceptions": entries + [entries[0]]}),                     # duplicate id
              json.dumps({"schema": schema, "exceptions": entries + [{**entries[0], "sha256": "0" * 64}]})]
    path = tmp_path / "e.json"
    for body in bodies:
        path.write_text(body, encoding="utf-8")
        with pytest.raises(gate.GateRefused, match="malformed"):
            gate.load_exceptions(str(path))
    with pytest.raises(gate.GateRefused):
        gate.load_exceptions(str(tmp_path / "absent.json"))


def test_restore_comparison_flags_missing_and_changed_platform_items():
    from scripts import b2_restore_check as rc
    source = _platform()
    copy = {**_platform(), "schemas": {"auth": ["owner", []]}, "extensions": {"vault": ["1.0", "vault"]}}
    found = {d["id"]: d for d in rc.platform_deviations(source, copy, {})}
    assert set(found) == {"schemas:auth", "event_triggers:watch", "server:major"} - {"server:major"}
    assert found["schemas:auth"]["change"] == "differs" and all(d["problem"] for d in found.values())
    # column positions: gaps left by dropped columns do not make a restored copy different
    assert rc._ranked([["t", "a", 1], ["t", "c", 5], ["u", "z", 3]]) == [["t", "a", 1], ["t", "c", 2], ["u", "z", 1]]


def _sample(**changes):
    return {"write_transactions": 0, "role_sessions": [], "sees_all_activity": True, "public_write_grants": 0,
            "write_counters": [], **changes}


@pytest.mark.parametrize("changes,failed", [
    ({"role_sessions": [{"pid": 1, "application_name": "Supavisor"}]}, "no_other_sessions_for_role"),
    ({"role_sessions": [{"pid": 1, "application_name": "sciphr-b2-gate"}]}, "no_other_sessions_for_role"),
    ({"sees_all_activity": False}, "session_activity_visible"),
])
@pytest.mark.parametrize("side", ["before", "after"])
def test_freeze_checks_fail_closed_on_either_sample(changes, failed, side):
    from scripts import b2_backup as bk
    man = {"sequences_S0": 1, "sequences_S1": 1, "tables": 1, "tables_after_dump": 1}
    samples = {"before": _sample(), "after": _sample()}
    clean = bk.freeze_checks(samples["before"], samples["after"], man)
    assert set(clean) == set(gate.FREEZE_CHECKS) and all(clean.values())
    samples[side] = _sample(**changes)
    result = bk.freeze_checks(samples["before"], samples["after"], man)
    assert [k for k, v in result.items() if not v] == [failed]


def test_session_detection_does_not_trust_application_names():
    from scripts import b2_backup as bk
    where = bk.OTHER_SESSIONS_SQL.split(" WHERE ")[1]
    assert "application_name" not in where and "pid <> pg_backend_pid()" in where
