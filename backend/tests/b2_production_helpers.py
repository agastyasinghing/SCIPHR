"""Builders shared by the production-gate tests.  Synthetic values only."""
import copy
import datetime as dt
import json

from scripts import b2_production as gate

CODE = {"migration_commit": gate.MIGRATION_COMMIT, "gate_commit": "0" * 40, "manifest_version": "b2-additive-1",
        "up_sha256": "a" * 64, "down_sha256": "b" * 64}


def iso(minutes=0):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)).isoformat()


def record(observed, action="up", approval_id="test-approval-0001"):
    rec = gate.template(copy.deepcopy({**observed, "code": observed.get("code", CODE)}), action)
    rec.update(approval_id=approval_id, approver="test approver", approved_at=iso(-5), expires_at=iso(30),
               window_start=iso(-10), window_end=iso(30))
    return rec


def write_files(folder, rec, label="FREEZE test backup", report="rehearsal passed\n", tag="a"):
    """Write manifest, report and record; fill the evidence hashes.  Returns migrate() kwargs."""
    man = folder / f"manifest_{tag}.json"
    man.write_text(json.dumps({"project": gate.PROJECT_REF, "label": label, "tables": rec["baseline"]["tables"],
                               "sequences_S0": rec["baseline"]["sequences"]}), encoding="utf-8")
    rep = folder / f"report_{tag}.md"
    rep.write_text(report, encoding="utf-8")
    rec["evidence"] = {"backup_manifest_sha256": gate._sha_file(str(man)),
                       "rehearsal_report_sha256": gate._sha_file(str(rep))}
    path = folder / f"record_{tag}.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return {"approval_path": str(path), "manifest_path": str(man), "report_path": str(rep)}


FAKE_OBSERVED = {
    "endpoint": {"host": "db.example", "port": 5432, "connection_type": "direct", "sslmode": "verify-full",
                 "ca_sha256": "c" * 64},
    "database": {"name": "postgres", "oid": 5, "system_identifier": None},
    "role": {"current_user": "postgres", "session_user": "postgres"},
    "baseline": {"state": "LEGACY", "b2_rows": None, "tables": {"fights": {"count": 1, "digest": "d"}},
                 "sequences": {"columns": [], "rows": []}, "catalog_security_sha256": "e" * 64,
                 "default_guard": {"direct_nextval": True}, "insert_inventory": []},
}
