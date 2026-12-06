"""
FTR-01B2-2 — migration rehearsal tests on a REAL, DISPOSABLE, LOCAL PostgreSQL.

Every test in this module runs against actual PostgreSQL (never SQLite, never mocked
connections).  They are skipped unless SCIPHR_TEST_DATABASE_URL names a LOOPBACK server;
each test creates and drops its own ``sciphr_test_*`` database.  Supabase / DATABASE_URL /
backend/.env are never read.  All data is synthetic.
"""
import copy
import os
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts import b2_schema as b2s  # noqa: E402
from scripts import b2_schema_rehearsal as rh  # noqa: E402

pytestmark = pytest.mark.skipif(
    not os.environ.get(b2s.ENV_VAR),
    reason=f"{b2s.ENV_VAR} not set: no local PostgreSQL available, PostgreSQL rehearsal tests skipped")

M = b2s.load_manifest()
NEW = {t: [c["name"] for c in cols] for t, cols in M["new_columns"].items()}


@pytest.fixture()
def pg():
    try:
        admin, admin_url = rh.admin_engine()
        name, url = rh.create_disposable_db(admin, admin_url, prefix="sciphr_test")
    except OperationalError as exc:                                   # server not reachable
        pytest.skip(f"local PostgreSQL unreachable ({type(exc).__name__})")
    engine = create_engine(url)
    rh.build_legacy_schema(engine)
    rh.seed_synthetic(engine)
    yield engine
    engine.dispose()
    rh.drop_disposable_db(admin, name)
    admin.dispose()


def snap(engine):
    with engine.connect() as c:
        s = rh.snapshot(c)
        c.rollback()
    return s


def state(engine):
    with engine.connect() as c:
        st = b2s.inspect_state(c)
        c.rollback()
    return st


def run(engine, sql):
    with engine.begin() as c:
        c.exec_driver_sql(sql)


# ------------------------------ full rehearsal -------------------------------- #

def test_full_rehearsal_A_to_I_passes_on_real_postgres():
    rep = rh.run_rehearsal()
    assert rep["passed"], rep["steps"]
    assert rep["steps"]["A_B_C"]["server"]["server_version"].startswith(("14", "15", "16", "17"))
    e = rep["steps"]["E_verify"]
    assert e["legacy_row_checksums_identical"] and e["no_row_rewritten_xmin_ctid_identical"]
    assert all(e["behaviour"].values())


def test_target_is_the_local_disposable_database(pg):
    with pg.connect() as c:
        ident = b2s.verify_connected_target(c)
    assert ident["database"].startswith("sciphr_test_") and ident["server_addr"].startswith("127.0.0.1")


# --------------------------- forward / rollback behaviour ---------------------- #

def test_forward_adds_only_intended_objects_and_preserves_legacy(pg):
    before = snap(pg)
    with pg.connect() as c:
        sums0 = rh.full_checksums(c, before, {})
        c.rollback()
    out = b2s.apply_forward(pg)
    assert (out["before"], out["after"]) == ("LEGACY", "APPLIED")
    after = snap(pg)
    d = rh.diff_snapshots(before, after)
    assert sorted(d["fights"]["columns_added"]) == sorted(NEW["fights"])
    assert sorted(d["fighters"]["columns_added"]) == sorted(NEW["fighters"])
    assert d["fights"]["indexes_added"] == ["uq_fights_source_fight_url"]
    assert d["fighters"]["indexes_added"] == ["ix_fighters_source_fighter_url"]
    for t, v in d.items():
        assert not (v["columns_removed"] or v["columns_changed"] or v["indexes_removed"] or v["indexes_changed"]
                    or v["constraints_added"] or v["constraints_removed"] or v["constraints_changed"]
                    or v["rowcount_changed"]), t
    for t in M["touched_tables"]:
        assert all(c[4] == "YES" for c in after[t]["columns"] if c[0] in NEW[t])
        assert all(c[5] is None for c in after[t]["columns"] if c[0] in NEW[t])         # no defaults
    for t in M["protected_untouched_tables"]:
        assert after[t] == before[t]
    with pg.connect() as c:
        sums1 = rh.full_checksums(c, after, NEW)
        c.rollback()
    for t in sums0:
        assert sums0[t]["per_row"] == sums1[t]["per_row"] and sums0[t]["physical"] == sums1[t]["physical"], t


def test_new_columns_hold_null_and_legacy_data_untouched_by_forward(pg):
    b2s.apply_forward(pg)
    with pg.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM fighters WHERE latest_features IS NOT NULL")).scalar() == 7   # ORM stores JSON null as the json literal
        assert c.execute(text("SELECT COUNT(*) FROM fights WHERE method IS NOT NULL")).scalar() == 0
        assert b2s.b2_data_rows(c) == {"fights": 0, "fighters": 0}
        c.rollback()


def test_constraint_behaviour_unique_fight_url_nonunique_fighter_url(pg):
    b2s.apply_forward(pg)
    beh = rh.behaviour_checks(pg)
    assert beh == {"null_urls_accepted_many_rows": True, "duplicate_fight_url_rejected": True,
                   "rendon_two_rows_share_fighter_url": True, "jsonb_and_char1_roundtrip": True,
                   "char1_rejects_two_chars": True}
    assert b2s.b2_data_rows(pg.connect()) == {"fights": 0, "fighters": 0}      # checks rolled back


def test_rollback_restores_exact_schema_and_data(pg):
    before = snap(pg)
    with pg.connect() as c:
        sums0 = rh.full_checksums(c, before, {})
        c.rollback()
    b2s.apply_forward(pg)
    out = b2s.apply_rollback(pg)
    assert (out["before"], out["after"]) == ("APPLIED", "LEGACY")
    after = snap(pg)
    assert after == before                                  # incl. ordinal positions, attnums, indexes, constraints
    with pg.connect() as c:
        sums2 = rh.full_checksums(c, after, {})
        c.rollback()
    assert all(sums0[t]["per_row"] == sums2[t]["per_row"] and sums0[t]["physical"] == sums2[t]["physical"] for t in sums0)


def test_reapply_after_rollback_is_logically_deterministic(pg):
    b2s.apply_forward(pg)
    first = snap(pg)
    b2s.apply_rollback(pg)
    b2s.apply_forward(pg)
    second = snap(pg)
    assert rh.normalize_positions(first) == rh.normalize_positions(second)
    assert state(pg)["status"] == "APPLIED"


# ------------------------------- fail-closed cases ----------------------------- #

def assert_refused_unchanged(pg, fn, status=None, match=None):
    before = snap(pg)
    with pytest.raises(b2s.MigrationError, match=match):
        fn()
    assert snap(pg) == before                               # nothing changed
    if status:
        assert state(pg)["status"] == status


def test_second_application_refused(pg):
    b2s.apply_forward(pg)
    assert_refused_unchanged(pg, lambda: b2s.apply_forward(pg), "APPLIED", "state is APPLIED")


def test_rollback_of_unapplied_migration_refused(pg):
    assert_refused_unchanged(pg, lambda: b2s.apply_rollback(pg), "LEGACY", "state is LEGACY")


def test_missing_table_refused(pg):
    run(pg, "DROP TABLE narrative_outcomes, odds_history, predictions_log CASCADE; DROP TABLE event_fights; DROP TABLE events;")
    run(pg, "ALTER TABLE fights RENAME TO fights_gone")
    st = state(pg)
    assert st["status"] == "INCONSISTENT" and "MISSING_TABLE:fights" in st["issues"]
    with pytest.raises(b2s.MigrationError, match="MISSING_TABLE"):
        b2s.apply_forward(pg)
    assert state(pg)["new_columns_present"] == 0


def test_wrong_legacy_schema_refused(pg):
    run(pg, "ALTER TABLE fights ALTER COLUMN winner TYPE varchar(40)")
    with pytest.raises(b2s.MigrationError, match="LEGACY_COLUMN_CHANGED:fights.winner"):
        b2s.apply_forward(pg)
    assert state(pg)["new_columns_present"] == 0


def test_unknown_extra_legacy_column_refused(pg):
    run(pg, "ALTER TABLE fighters ADD COLUMN surprise integer")
    with pytest.raises(b2s.MigrationError, match="LEGACY_UNKNOWN_COLUMN:fighters.surprise"):
        b2s.apply_forward(pg)


def test_missing_legacy_column_refused(pg):
    run(pg, "ALTER TABLE fighters DROP COLUMN style")
    with pytest.raises(b2s.MigrationError, match="LEGACY_COLUMN_MISSING:fighters.style"):
        b2s.apply_forward(pg)


def test_conflicting_preexisting_column_wrong_type_refused(pg):
    run(pg, "ALTER TABLE fights ADD COLUMN division_std integer")
    st = state(pg)
    assert st["status"] == "INCONSISTENT" and any(i.startswith("COLUMN_CONFLICT:fights.division_std") for i in st["issues"])
    with pytest.raises(b2s.MigrationError, match="COLUMN_CONFLICT"):
        b2s.apply_forward(pg)
    with pytest.raises(b2s.MigrationError):
        b2s.apply_rollback(pg)                              # and rollback must not "clean up" someone else's column
    assert state(pg)["present_by_table"]["fights"] == ["division_std"]


def test_conflicting_not_null_preexisting_column_refused(pg):
    run(pg, "ALTER TABLE fighters ADD COLUMN sex char(1) NOT NULL DEFAULT 'M'")
    with pytest.raises(b2s.MigrationError, match="COLUMN_CONFLICT:fighters.sex"):
        b2s.apply_forward(pg)


def test_conflicting_index_name_refused(pg):
    run(pg, "CREATE INDEX uq_fights_source_fight_url ON fights (winner)")
    st = state(pg)
    assert st["status"] == "INCONSISTENT" and "INDEX_CONFLICT:uq_fights_source_fight_url" in st["issues"]
    with pytest.raises(b2s.MigrationError, match="INDEX_CONFLICT"):
        b2s.apply_forward(pg)
    assert state(pg)["new_columns_present"] == 0


def test_index_name_taken_by_a_table_refused(pg):
    run(pg, "CREATE TABLE ix_fighters_source_fighter_url (x int)")
    with pytest.raises(b2s.MigrationError, match="INDEX_NAME_TAKEN_BY_NON_INDEX"):
        b2s.apply_forward(pg)


def test_partial_migration_refused_both_ways(pg):
    run(pg, "ALTER TABLE fights ADD COLUMN source_fight_url TEXT, ADD COLUMN result_category TEXT")
    st = state(pg)
    assert st["status"] == "PARTIAL" and st["new_columns_present"] == 2
    assert_refused_unchanged(pg, lambda: b2s.apply_forward(pg), "PARTIAL", "state is PARTIAL")
    assert_refused_unchanged(pg, lambda: b2s.apply_rollback(pg), "PARTIAL", "state is PARTIAL")


def test_failure_midway_rolls_back_whole_transaction(pg, monkeypatch):
    real = b2s.load_sql
    monkeypatch.setattr(b2s, "load_sql", lambda d, m=None: real(d, m) + "\nSELECT 1/0;\n")
    before = snap(pg)
    with pytest.raises(Exception):
        b2s.apply_forward(pg)
    assert snap(pg) == before and state(pg)["status"] == "LEGACY"      # all-or-nothing DDL


def test_post_verification_failure_rolls_back(pg, monkeypatch):
    real = b2s.load_sql
    monkeypatch.setattr(b2s, "load_sql", lambda d, m=None: real(d, m) + "\nALTER TABLE public.fights ADD COLUMN extra_unexpected TEXT;\n")
    before = snap(pg)
    with pytest.raises(b2s.MigrationError, match="post-up verification failed"):
        b2s.apply_forward(pg)
    assert snap(pg) == before


def test_rollback_refuses_to_destroy_b2_data_without_flag(pg):
    b2s.apply_forward(pg)
    run(pg, "UPDATE fights SET result_category = 'KO_TKO' WHERE id = (SELECT min(id) FROM fights)")
    applied = snap(pg)
    with pytest.raises(b2s.MigrationError, match="would delete B2 data"):
        b2s.apply_rollback(pg)
    assert snap(pg) == applied
    out = b2s.apply_rollback(pg, allow_data_loss=True)
    assert out["after"] == "LEGACY"


def test_wrong_target_environment_refused_at_the_server(pg):
    admin, admin_url = rh.admin_engine()                    # connects to the maintenance DB 'postgres'
    try:
        with pytest.raises(b2s.TargetRefused, match="not a disposable test database"):
            b2s.apply_forward(admin)
        with pytest.raises(b2s.TargetRefused):
            b2s.status(admin)
    finally:
        admin.dispose()
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_target_url(str(admin_url.render_as_string(hide_password=False)), {})


def test_cli_status_up_down_via_environment(pg, capsys):
    env = {b2s.ENV_VAR: pg.url.render_as_string(hide_password=False)}
    assert b2s.main(["status"], environ=env) == 0
    assert b2s.main(["up"], environ=env) == 0
    assert b2s.main(["up"], environ=env) == 1                # second application refused
    assert b2s.main(["down"], environ=env) == 0
    assert b2s.main(["down"], environ=env) == 1              # rollback of unapplied refused
    capsys.readouterr()


# ------------------------------ backend compatibility -------------------------- #

def test_existing_backend_reads_identically_before_after_and_post_rollback(pg):
    from unittest.mock import MagicMock
    from fastapi.testclient import TestClient
    import main as app_module
    from main import app
    from golden_feature_calculator import GoldenFeatureCalculator

    app.router.on_startup.clear()
    app.router.on_shutdown.clear()
    calc = GoldenFeatureCalculator(pg)
    names = {"Alpha One", "Bruno Silva", "Montserrat Rendon", "Montse Rendon", "Aaron Pico", "Charlie Three"}
    predictor = MagicMock()
    predictor.search_fighter.side_effect = lambda n: n if n in names else None
    predictor.feature_calculator = calc
    app_module.engine, app_module.predictor, app_module.orchestrator = pg, predictor, MagicMock()

    def capture():
        out = {}
        with TestClient(app, raise_server_exceptions=False) as c:
            for url in ("/fighters?limit=5000", "/fighter/Alpha One", "/fighter/Bruno Silva",
                        "/fighter/Montse Rendon", "/fighter/Aaron Pico", "/fighter/Alpha One/history",
                        "/fighter/Bruno Silva/history"):
                r = c.get(url)
                out[url] = (r.status_code, r.json())
        out["calc:Alpha One"] = calc.get_latest_fighter_stats("Alpha One")
        out["calc:Pico"] = calc.get_latest_fighter_stats("Aaron Pico")
        return out

    try:
        legacy = capture()
        assert all(code == 200 for code, _ in (v for k, v in legacy.items() if k.startswith("/")))
        b2s.apply_forward(pg)
        migrated = capture()                                # SELECT * now returns extra columns: output must not change
        b2s.apply_rollback(pg)
        rolled_back = capture()
    finally:
        app_module.engine = app_module.predictor = app_module.orchestrator = None
    assert migrated == legacy
    assert rolled_back == legacy
    with pg.connect() as c:                                 # prediction inputs/logs untouched throughout
        assert c.execute(text("SELECT COUNT(*) FROM predictions_log")).scalar() == 1
        assert c.execute(text("SELECT COUNT(*) FROM fights WHERE method IS NOT NULL")).scalar() == 0
        c.rollback()
