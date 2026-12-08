"""Builders shared by the production-gate tests.  Synthetic values and throwaway keys only."""
import copy
import datetime as dt
import hashlib
import json
import os
import subprocess

from scripts import b2_production as gate

CODE = {"migration_commit": gate.MIGRATION_COMMIT, "gate_commit": "0" * 40, "manifest_version": "b2-additive-1",
        "up_sha256": "a" * 64, "down_sha256": "b" * 64}
SIGNER = "approver@test"
FAKE_SECURITY = {"relations": [["fights", "r", "postgres", True, False, None, None]]}
FAKE_CATALOG = {"columns": [["fights", "id", "integer", "int4", "NO", None, 1]]}
EMPTY_PLATFORM = {**{kind: {} for kind in gate.PLATFORM_SQL}, "references": {}}


def iso(minutes=0):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)).isoformat()


def keygen_tool():
    return next(p for p in gate.SSH_KEYGEN if os.path.isfile(p))


def make_key(folder, name="key"):
    """Returns (private key path, allowed_signers path)."""
    private = folder / name
    subprocess.run([keygen_tool(), "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(private)], check=True,
                   capture_output=True)
    public = (folder / f"{name}.pub").read_text().split()[:2]
    signers = folder / f"{name}.signers"
    signers.write_text(f'{SIGNER} namespaces="{gate.SIGNATURE_NAMESPACE}" {public[0]} {public[1]}\n')
    return str(private), str(signers)


def sign(path, private, namespace=gate.SIGNATURE_NAMESPACE):
    signature = str(path) + ".sig"
    if os.path.exists(signature):
        os.remove(signature)
    subprocess.run([keygen_tool(), "-Y", "sign", "-n", namespace, "-f", private, str(path)], check=True,
                   capture_output=True)
    return signature


def record(observed, action="up", approval_id="test-approval-0001"):
    rec = gate.template(copy.deepcopy({**observed, "code": observed.get("code", CODE)}), action)
    rec.update(approval_id=approval_id, approver=SIGNER, approved_at=iso(-5), expires_at=iso(30),
               window_start=iso(-10), window_end=iso(30))
    return rec


def write_files(folder, rec, private, tag="a", manifest=None, report=None, report_text=None):
    """Write a dump stand-in, manifest, restore report and signed record.  ``manifest``/``report``
    override top-level keys.  Returns migrate() keyword arguments."""
    dump = folder / f"dump_{tag}.gpg"
    dump.write_bytes(f"encrypted dump {tag}".encode())
    man = {"schema": gate.BACKUP_SCHEMA, "tool_commit": rec["code"]["gate_commit"], "project": gate.PROJECT_REF,
           "database": rec["database"], "snapshot_id": "00000003-0000001B-1", "start_utc": iso(-40), "end_utc": iso(-35),
           "state": rec["baseline"]["state"], "tables": rec["baseline"]["tables"],
           "tables_after_dump": rec["baseline"]["tables"], "sequences_S0": rec["baseline"]["sequences"],
           "sequences_S1": rec["baseline"]["sequences"], "mode": "freeze",
           "security": FAKE_SECURITY, "catalog": FAKE_CATALOG, "generation": rec["baseline"]["generation"],
           "default_guard": rec["baseline"]["default_guard"], "insert_inventory": rec["baseline"]["insert_inventory"],
           "platform": EMPTY_PLATFORM,
           "freeze_checks": {name: True for name in gate.FREEZE_CHECKS},
           "dump": {"file": dump.name, "sha256_plain": "9" * 64, "sha256_encrypted": gate._sha_file(str(dump)),
                    "bytes_encrypted": dump.stat().st_size}}
    man.update(manifest or {})
    man_path = folder / f"manifest_{tag}.json"
    man_path.write_text(json.dumps(man), encoding="utf-8")
    rep = {"schema": gate.RESTORE_SCHEMA, "tool_commit": rec["code"]["gate_commit"],
           "manifest_sha256": hashlib.sha256(man_path.read_bytes()).hexdigest(),
           "dump_sha256_plain": man["dump"]["sha256_plain"], "dump_sha256_encrypted": man["dump"]["sha256_encrypted"],
           "sequences_S2": man["sequences_S0"], "tables_restored": man["tables"],
           "checks": {name: True for name in gate.RESTORE_CHECKS}, "accepted": True, "completed_utc": iso(-20),
           "platform_deviations": []}
    rep.update(report or {})
    rep_path = folder / f"report_{tag}.json"
    rep_path.write_text(report_text if report_text is not None else json.dumps(rep), encoding="utf-8")
    rec["evidence"] = {"backup_manifest_sha256": gate._sha_file(str(man_path)),
                       "rehearsal_report_sha256": gate._sha_file(str(rep_path))}
    path = folder / f"record_{tag}.json"
    path.write_text(json.dumps(rec), encoding="utf-8")
    return {"approval_path": str(path), "signature_path": sign(path, private), "manifest_path": str(man_path),
            "report_path": str(rep_path), "dump_path": str(dump)}


_SEQUENCES = {"columns": ["sequence"], "rows": [["public.fights_id_seq"]]}
FAKE_OBSERVED = {
    "endpoint": {"host": "db.example", "port": 5432, "connection_type": "direct", "sslmode": "verify-full",
                 "ca_sha256": "c" * 64},
    "database": {"name": "postgres", "oid": 5, "system_identifier": None},
    "role": {"current_user": "postgres", "session_user": "postgres"},
    "baseline": {"state": "LEGACY", "b2_rows": None, "tables": {f"t{i}": {"count": 1, "digest": "d"} for i in range(7)},
                 "sequences": _SEQUENCES,
                 "catalog_security_sha256": gate._sha_json({"security": FAKE_SECURITY, "catalog": FAKE_CATALOG}), "generation": {"fights": 7, "fighters": 32},
                 "default_guard": {"direct_nextval": True}, "insert_inventory": []},
}
