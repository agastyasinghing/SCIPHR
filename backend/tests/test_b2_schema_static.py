"""
FTR-01B2-2 — static (no database) checks of the additive migration: guards, SQL/manifest
consistency, isolation.  These never connect to any database.
"""
import hashlib
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_schema as b2s  # noqa: E402

HERE = os.path.dirname(__file__)
MIG = os.path.join(HERE, "..", "db", "b2_migration")


def sql(name):
    return open(os.path.join(MIG, name), encoding="utf-8").read().replace("\r\n", "\n")


UP, DOWN = sql("001_b2_additive_schema.up.sql"), sql("001_b2_additive_schema.down.sql")
M = b2s.load_manifest()
NEW_FIGHTS = [c["name"] for c in M["new_columns"]["fights"]]
NEW_FIGHTERS = [c["name"] for c in M["new_columns"]["fighters"]]


# ---------------------------- target guards -------------------------------- #

LOCAL_OK = "postgresql://postgres:@127.0.0.1:5432/sciphr_test_abc"


@pytest.mark.parametrize("url", [
    None, "", "   ",
    "postgresql://u:p@db.abcdefgh.supabase.co:5432/postgres",                  # Supabase
    "postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:6543/sciphr_test_x",
    "postgresql://u:p@db.example.com:5432/sciphr_test_x",                       # unrecognised remote
    "postgresql://u:p@10.0.0.5:5432/sciphr_test_x",
    "postgresql://u:p@127.0.0.1.evil.com:5432/sciphr_test_x",                   # loopback-looking host
    "postgresql://postgres:@127.0.0.1:5432/postgres",                           # not a disposable name
    "postgresql://postgres:@127.0.0.1:5432/sciphr",                             # production-like name
    "postgresql://postgres:@127.0.0.1:5432/",                                   # no database
    "postgresql://postgres:@127.0.0.1:5432/sciphr_test_UPPER",
    "sqlite:///x.db", "mysql://u:p@127.0.0.1/sciphr_test_x",
    "not a url",
])
def test_target_refused(url):
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_target_url(url, environ={})


def test_local_disposable_target_accepted():
    u = b2s.validate_target_url(LOCAL_OK, environ={})
    assert u.database == "sciphr_test_abc" and u.host == "127.0.0.1"
    assert b2s.validate_target_url("postgresql://x@localhost/sciphr_rehearsal_1a2b", environ={})


def test_target_equal_to_database_url_is_refused():
    with pytest.raises(b2s.TargetRefused, match="DATABASE_URL"):
        b2s.validate_target_url(LOCAL_OK, environ={"DATABASE_URL": LOCAL_OK})


def test_unspecified_target_env_is_refused():
    with pytest.raises(b2s.TargetRefused, match="no target"):
        b2s.target_from_env({"DATABASE_URL": "postgresql://prod.supabase.co/postgres"})   # prod URL is NOT a fallback


def test_cli_refuses_production_like_target_without_connecting(capsys):
    env = {b2s.ENV_VAR: "postgresql://u:p@db.x.supabase.co:5432/postgres"}
    assert b2s.main(["up"], environ=env) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert b2s.main(["status"], environ={}) == 1


def test_admin_url_gate_requires_loopback():
    assert b2s.validate_admin_url("postgresql://postgres:@127.0.0.1:5432/postgres", {})
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_admin_url("postgresql://u:p@db.x.supabase.co:5432/postgres", {})
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_admin_url("postgresql://u:p@db.example.com:5432/postgres", {})


def test_runner_never_reads_env_files_or_database_url_value():
    src = open(b2s.__file__, encoding="utf-8").read()
    assert "dotenv" not in src and not re.search(r"open\([^)]*\.env", src)
    # DATABASE_URL appears only as the value to be *refused*, never as a connection source
    assert not re.search(r"create_engine\(\s*(os\.)?environ", src)
    assert src.count('"DATABASE_URL"') == 1


# ------------------------- SQL <-> manifest consistency ---------------------- #

def cols_in(block):
    return re.findall(r"^\s*(?:ADD|DROP) COLUMN (\w+)", block, re.M)


def table_block(text_, table):
    m = re.search(rf"ALTER TABLE public\.{table}\n(.*?);", text_, re.S)
    return m.group(1)


def test_manifest_inventory():
    assert (len(NEW_FIGHTS), len(NEW_FIGHTERS)) == (15, 13)
    assert M["touched_tables"] == ["fights", "fighters"]
    assert [i["name"] for i in M["new_indexes"]] == ["uq_fights_source_fight_url", "ix_fighters_source_fighter_url"]


def test_up_adds_exactly_manifest_columns_with_manifest_types():
    assert cols_in(table_block(UP, "fights")) == NEW_FIGHTS
    assert cols_in(table_block(UP, "fighters")) == NEW_FIGHTERS
    for table in ("fights", "fighters"):
        decl = dict(re.findall(r"ADD COLUMN (\w+)\s+([A-Z]+(?: PRECISION)?(?:\(\d\))?)", table_block(UP, table)))
        for c in M["new_columns"][table]:
            assert decl[c["name"]] == c["pg_type"], c["name"]


def test_down_drops_exactly_the_same_columns():
    assert sorted(cols_in(table_block(DOWN, "fights"))) == sorted(NEW_FIGHTS)
    assert sorted(cols_in(table_block(DOWN, "fighters"))) == sorted(NEW_FIGHTERS)
    assert re.findall(r"DROP INDEX public\.(\w+)", DOWN) == [i["name"] for i in reversed(M["new_indexes"])]


def test_up_is_additive_and_nullable_only():
    body = re.sub(r"--.*", "", UP)
    for forbidden in ("NOT NULL", "DEFAULT", "DROP", "UPDATE", "INSERT", "DELETE", "TRUNCATE",
                      "RENAME", "ALTER COLUMN", "REFERENCES", "IF NOT EXISTS", "CONSTRAINT", "CHECK"):
        assert forbidden not in body.upper(), forbidden
    assert set(re.findall(r"ALTER TABLE public\.(\w+)", body)) == {"fights", "fighters"}


def test_down_has_no_idempotency_or_destructive_extras():
    body = re.sub(r"--.*", "", DOWN)
    for forbidden in ("IF EXISTS", "CASCADE", "UPDATE", "INSERT", "DELETE", "TRUNCATE", "DROP TABLE"):
        assert forbidden not in body.upper(), forbidden


def test_index_definitions():
    assert "CREATE UNIQUE INDEX uq_fights_source_fight_url ON public.fights (source_fight_url);" in UP
    assert "CREATE INDEX ix_fighters_source_fighter_url ON public.fighters (source_fighter_url);" in UP
    assert not re.search(r"UNIQUE[^;]*fighters", UP)           # fighter URL must never be unique (Rendon)
    assert "result_detail" not in UP and "result_detail" not in json.dumps(M)


def test_divisions_fought_is_jsonb_and_types_sensible():
    t = {c["name"]: c["pg_type"] for c in M["new_columns"]["fighters"]}
    assert t["divisions_fought"] == "JSONB" and t["height_cm_src"] == "DOUBLE PRECISION"
    f = {c["name"]: c["pg_type"] for c in M["new_columns"]["fights"]}
    assert f["is_title_bout"] == "BOOLEAN" and f["finish_round"] == "SMALLINT"


def test_manifest_hash_pins_match_files_and_tampering_is_detected(monkeypatch):
    for d in ("up", "down"):
        entry = M["files"][d]
        assert hashlib.sha256(sql(entry["path"]).encode()).hexdigest() == entry["sha256_lf"]
        assert b2s.load_sql(d) == sql(entry["path"])
    tampered = json.loads(json.dumps(M))
    tampered["files"]["up"]["sha256_lf"] = "0" * 64
    with pytest.raises(b2s.MigrationError, match="manifest hash"):
        b2s.load_sql("up", tampered)


def test_no_legacy_or_protected_table_is_referenced_by_ddl():
    for table in M["protected_untouched_tables"]:
        assert not re.search(rf"\bpublic\.{table}\b", UP + DOWN)


# ------------------------------- isolation ----------------------------------- #

def test_models_and_prediction_code_do_not_know_about_b2_columns():
    root = os.path.join(HERE, "..", "..")
    new = set(NEW_FIGHTS) | set(NEW_FIGHTERS)
    watched = [os.path.join(root, "backend", "db", "models.py"), os.path.join(root, "src", "golden_feature_calculator.py"),
               os.path.join(root, "src", "predictor_golden.py"), os.path.join(root, "backend", "main.py")]
    watched += [os.path.join(root, "backend", "intelligence", f)
                for f in os.listdir(os.path.join(root, "backend", "intelligence")) if f.endswith(".py")]
    watched += [os.path.join(root, "backend", "fighter_profile", f)
                for f in os.listdir(os.path.join(root, "backend", "fighter_profile")) if f.endswith(".py")]
    for path in watched:
        txt = open(path, encoding="utf-8").read()
        for col in sorted(new - {"sex", "source_provenance"}):      # 'sex' is too generic a word to grep for
            assert not re.search(rf"\b{col}\b", txt), (os.path.basename(path), col)


def test_migration_sql_never_mentions_protected_columns():
    for col in ("latest_features", "method", "weight_class", "weight_lbs", "height_cm", "reach_cm"):
        assert not re.search(rf"\b{col}\b(?!_src)", UP + DOWN), col


# ------------------------------ R1 guards (no database) ---------------------- #

@pytest.mark.parametrize("url", [
    LOCAL_OK + "?host=127.0.0.2", LOCAL_OK + "?hostaddr=10.1.2.3", LOCAL_OK + "?service=prod",
    LOCAL_OK + "?options=-csearch_path%3Dx", LOCAL_OK + "?sslmode=disable", LOCAL_OK + "?",
    "postgresql://postgres:@127.0.0.1,db.prod.example:5432/sciphr_test_abc",           # multi-host
])
def test_any_query_parameter_or_multihost_is_refused(url):
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_target_url(url, environ={})
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_admin_url(url.replace("sciphr_test_abc", "postgres"), environ={})


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "127.0.0.1", "[::1]", "127.0.0.2", "127.1.2.3"])
def test_host_spellings_collapse_to_one_identity(host):
    prot = f"postgresql://u:p@{host}:5432/sciphr_test_abc"
    with pytest.raises(b2s.TargetRefused, match="same database"):
        b2s.validate_target_url(LOCAL_OK, environ={"DATABASE_URL": prot})


def test_different_port_or_database_is_not_the_protected_target():
    assert b2s.validate_target_url(LOCAL_OK, {"DATABASE_URL": "postgresql://u:p@localhost:5433/sciphr_test_abc"})
    assert b2s.validate_target_url(LOCAL_OK, {"DATABASE_URL": "postgresql://u:p@localhost:5432/other"})


def test_mutation_entry_points_apply_the_guards_themselves():
    import inspect
    assert "guard_engine(engine, environ)" in inspect.getsource(b2s._run)
    assert "verify_bound_connection(conn, url, environ)" in inspect.getsource(b2s._run)
    assert "guard_engine" in inspect.getsource(b2s.status)
    from scripts import b2_schema_rehearsal as rh
    for fn in (rh.create_disposable_db, rh.drop_disposable_db):
        src = inspect.getsource(fn)
        assert src.count("admin.connect()") == 1 and "_verify_admin(c, " in src     # verify and mutate on one
    assert "verify_bound_connection" in inspect.getsource(rh._verify_admin)


def test_apply_forward_with_hostile_engine_is_refused_without_connecting():
    from sqlalchemy import create_engine
    for url in (LOCAL_OK + "?host=127.0.0.2", "postgresql://u:p@db.x.supabase.co:5432/sciphr_test_a",
                "postgresql://u:p@localhost/postgres"):
        with pytest.raises(b2s.TargetRefused):
            b2s.apply_forward(create_engine(url), environ={})
        with pytest.raises(b2s.TargetRefused):
            b2s.apply_rollback(create_engine(url), allow_data_loss=True, environ={})


# ------------------------- R2: PostgreSQL 17 column options ------------------ #

@pytest.mark.parametrize("options,version,unowned", [
    (None, 160002, False), (None, 170012, False),
    (["pg_attver=27305544"], 170012, False),
    (["pg_attver=27305544"], 160002, True), (["pg_attver=27305544"], 180000, True),      # only verified on 17
    (["pg_attver=1", "n_distinct=5"], 170012, True), (["n_distinct=5", "pg_attver=1"], 170012, True),
    (["n_distinct=5"], 170012, True), (["pg_other=1"], 170012, True), (["pg_attver=1", "pg_attver=2"], 170012, True),
    (["pg_attver="], 170012, True), (["pg_attver=abc"], 170012, True), (["pg_attver=-1"], 170012, True),
    (["pg_attver=1 "], 170012, True), (["xpg_attver=1"], 170012, True), ([], 170012, True),
])
def test_only_the_internal_pg17_attver_option_is_tolerated(options, version, unowned):
    assert b2s.has_unowned_options(options, version) is unowned


# ------------------------- R3: per-column settings ---------------------------- #

@pytest.mark.parametrize("args,expected", [
    ((-1, "x", "x", "", 160002), []), ((None, "x", "x", "", 170012), []), ((-1, "p", "p", "", 160002), []),
    ((42, "x", "x", "", 160002), ["statistics"]), ((42, "x", "x", "", 170012), ["statistics"]),
    ((0, "x", "x", "", 160002), ["statistics"]), ((0, "x", "x", "", 170012), ["statistics"]),
    ((None, "x", "x", "", 160002), ["statistics"]), ((-1, "x", "x", "", 170012), ["statistics"]),
    ((-1, "p", "x", "", 160002), ["storage"]), ((None, "m", "x", "", 170012), ["storage"]),
    ((-1, "x", "x", "p", 160002), ["compression"]), ((None, "x", "x", "l", 170012), ["compression"]),
    ((42, "p", "x", "p", 160002), ["statistics", "storage", "compression"]),
])
def test_only_the_observed_column_setting_defaults_are_clean(args, expected):
    assert b2s.changed_column_settings(*args) == expected
