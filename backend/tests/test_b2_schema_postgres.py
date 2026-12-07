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
        with pytest.raises(b2s.TargetRefused):              # URL gate: not a disposable database name
            b2s.apply_forward(admin)
        with pytest.raises(b2s.TargetRefused):
            b2s.status(admin)
        with admin.connect() as c:                          # server-side gate on the ACTUAL connection
            with pytest.raises(b2s.TargetRefused, match="not a disposable test database"):
                b2s.verify_connected_target(c)
    finally:
        admin.dispose()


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


# =========================================================================== #
# R1 — P1-A: effective target validation inside every mutation entry point     #
# =========================================================================== #
import re  # noqa: E402


def url_of(engine, **changes):
    u = engine.url
    return u.set(**changes) if changes else u


def render(u):
    return u.render_as_string(hide_password=False)


def test_same_db_through_localhost_spelling_is_refused_by_cli_and_api(pg, capsys):
    prod = render(url_of(pg, host="127.0.0.1"))                       # protected: spelled 127.0.0.1
    req = render(url_of(pg, host="localhost"))                        # requested: spelled localhost
    env = {"DATABASE_URL": prod, b2s.ENV_VAR: req}
    with pytest.raises(b2s.TargetRefused, match="same database as DATABASE_URL"):
        b2s.target_from_env(env)
    before = snap(pg)
    assert b2s.main(["up"], environ=env) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert snap(pg) == before and state(pg)["status"] == "LEGACY"     # unchanged


@pytest.mark.parametrize("protected_host,requested_host", [
    ("127.0.0.1", "localhost"), ("localhost", "127.0.0.1"), ("LOCALHOST", "127.0.0.1"),
    ("[::1]", "localhost"), ("127.0.0.2", "localhost"), ("127.0.0.1", "127.0.0.1")])
def test_same_protected_db_any_spelling_is_refused(pg, protected_host, requested_host):
    prot = render(url_of(pg)).replace("@127.0.0.1", f"@{protected_host}")
    req = render(url_of(pg)).replace("@127.0.0.1", f"@{requested_host}")
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_target_url(req, {"DATABASE_URL": prot})


def test_protected_alternate_variable_and_unparseable_protected_url_are_refused(pg):
    req = render(url_of(pg))
    with pytest.raises(b2s.TargetRefused):
        b2s.validate_target_url(req, {"SCIPHR_PROTECTED_DATABASE_URL": req})
    with pytest.raises(b2s.TargetRefused, match="unparseable"):
        b2s.validate_target_url(req, {"DATABASE_URL": "::::"})          # cannot prove it differs -> refuse
    other = render(url_of(pg, database="sciphr_test_elsewhere"))
    assert b2s.validate_target_url(req, {"DATABASE_URL": other})         # genuinely different DB: allowed


def test_direct_apply_forward_cannot_bypass_the_protected_target_check(pg):
    prot_env = {"DATABASE_URL": render(url_of(pg, host="localhost"))}   # same DB, different spelling
    before = snap(pg)
    with pytest.raises(b2s.TargetRefused, match="same database"):
        b2s.apply_forward(pg, environ=prot_env)                        # Engine supplied directly, no CLI
    with pytest.raises(b2s.TargetRefused):
        b2s.status(pg, environ=prot_env)
    assert snap(pg) == before and state(pg)["status"] == "LEGACY"


def test_direct_apply_rollback_cannot_bypass_the_protected_target_check(pg):
    b2s.apply_forward(pg)
    applied = snap(pg)
    prot_env = {"DATABASE_URL": render(url_of(pg, host="localhost"))}
    with pytest.raises(b2s.TargetRefused, match="same database"):
        b2s.apply_rollback(pg, environ=prot_env)
    with pytest.raises(b2s.TargetRefused):
        b2s.apply_rollback(pg, allow_data_loss=True, environ=prot_env)
    assert snap(pg) == applied and state(pg)["status"] == "APPLIED"


@pytest.mark.parametrize("query", ["host=127.0.0.2", "hostaddr=127.0.0.2", "service=prod",
                                    "options=-csearch_path%3Dx", "sslmode=disable", "target_session_attrs=any"])
def test_query_parameters_refused_before_any_connection(pg, query):
    bad_engine = create_engine(render(url_of(pg)) + "?" + query)
    before = snap(pg)
    with pytest.raises(b2s.TargetRefused, match="query parameters"):
        b2s.apply_forward(bad_engine)
    with pytest.raises(b2s.TargetRefused, match="query parameters"):
        b2s.apply_rollback(bad_engine)
    with pytest.raises(b2s.TargetRefused, match="query parameters"):
        b2s.validate_admin_url(render(url_of(pg, database="postgres")) + "?" + query, {})
    assert snap(pg) == before


def sciphr_dbs(admin):
    with admin.connect() as c:
        return sorted(r[0] for r in c.execute(text("SELECT datname FROM pg_database WHERE datname LIKE 'sciphr_%'")))


def test_rehearsal_create_and_drop_refused_before_mutation_when_url_has_host_override(pg):
    admin, admin_url = rh.admin_engine()
    try:
        redirected = create_engine(render(admin_url) + "?host=127.0.0.2", isolation_level="AUTOCOMMIT")
        before = sciphr_dbs(admin)
        with pytest.raises(b2s.TargetRefused, match="query parameters"):
            rh.create_disposable_db(redirected, admin_url)             # engine really passed in is what is checked
        victim = pg.url.database                                       # a live disposable DB
        with pytest.raises(b2s.TargetRefused, match="query parameters"):
            rh.drop_disposable_db(redirected, victim)
        assert sciphr_dbs(admin) == before and victim in before        # nothing created, nothing dropped
    finally:
        admin.dispose()


def test_rehearsal_create_and_drop_refused_when_effective_server_address_is_not_loopback(pg, monkeypatch):
    admin, admin_url = rh.admin_engine()
    try:
        before = sciphr_dbs(admin)
        real = b2s.server_identity
        monkeypatch.setattr(b2s, "server_identity", lambda c: dict(real(c), server_addr="127.0.0.2/32"))
        with pytest.raises(b2s.TargetRefused, match="not loopback"):
            rh.create_disposable_db(admin, admin_url)
        with pytest.raises(b2s.TargetRefused, match="not loopback"):
            rh.drop_disposable_db(admin, pg.url.database)
        with pytest.raises(b2s.TargetRefused, match="not loopback"):
            b2s.apply_forward(pg)
        assert sciphr_dbs(admin) == before and state(pg)["status"] == "LEGACY"
    finally:
        admin.dispose()


def test_locality_cannot_be_proven_for_a_tunnelled_server(pg, monkeypatch):
    """A URL that says 127.0.0.1 is not evidence: simulate a server that cannot read OUR temp file."""
    admin, admin_url = rh.admin_engine()
    try:
        before_dbs, before = sciphr_dbs(admin), snap(pg)
        monkeypatch.setattr(b2s, "_server_path_for_proof", lambda p: p + ".not_on_the_server")
        with pytest.raises(b2s.TargetRefused, match="cannot prove"):
            rh.create_disposable_db(admin, admin_url)
        with pytest.raises(b2s.TargetRefused, match="cannot prove"):
            rh.drop_disposable_db(admin, pg.url.database)
        with pytest.raises(b2s.TargetRefused, match="cannot prove"):
            b2s.apply_forward(pg)
        with pytest.raises(b2s.TargetRefused, match="cannot prove"):
            b2s.status(pg)
        assert sciphr_dbs(admin) == before_dbs and snap(pg) == before
    finally:
        admin.dispose()


def test_server_returning_wrong_nonce_is_refused(pg, monkeypatch):
    other = os.path.join(os.path.dirname(__file__), "..", "db", "b2_migration", "manifest.json")
    monkeypatch.setattr(b2s, "_server_path_for_proof", lambda p: os.path.abspath(other))   # exists, wrong content
    with pytest.raises(b2s.TargetRefused, match="different content"):
        b2s.apply_forward(pg)
    assert state(pg)["status"] == "LEGACY"


def test_nonce_files_are_cleaned_up(pg):
    import glob, tempfile
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "sciphr_b2_nonce_*")))
    b2s.status(pg)
    assert set(glob.glob(os.path.join(tempfile.gettempdir(), "sciphr_b2_nonce_*"))) == before


def test_legitimate_verified_local_disposable_database_is_allowed(pg):
    with pg.connect() as c:
        ident = b2s.verify_effective_server(c)
        c.rollback()
    assert ident["server_addr"].startswith("127.0.0.1") and ident["database"].startswith("sciphr_test_")
    assert b2s.apply_forward(pg, environ={"DATABASE_URL": "postgresql://u:p@prod.example.org:5432/app"})["after"] == "APPLIED"


# =========================================================================== #
# R1 — P1-B: rollback must never delete objects it does not own                #
# =========================================================================== #

EXTRA = {
    "A_extra_index": ["CREATE INDEX ix_extra_sex ON fighters (sex)"],
    "B_check_constraint": ["ALTER TABLE fighters ADD CONSTRAINT chk_extra_sex CHECK (sex IN ('M', 'F'))"],
    "C_default": ["ALTER TABLE fighters ALTER COLUMN sex SET DEFAULT 'M'"],
    "D_all_three": ["CREATE INDEX ix_extra_sex ON fighters (sex)",
                    "ALTER TABLE fighters ADD CONSTRAINT chk_extra_sex CHECK (sex IN ('M', 'F'))",
                    "ALTER TABLE fighters ALTER COLUMN sex SET DEFAULT 'M'"],
    "E1_index_on_other_b2_column": ["CREATE INDEX ix_extra_div ON fights (division_std)"],
    "E2_unique_on_other_b2_column": ["CREATE UNIQUE INDEX ux_extra_flag ON fighters (identity_flag)"],
    "E3_view_on_b2_column": ["CREATE VIEW v_extra AS SELECT id, identity_flag FROM fighters"],
    "E4_fk_style_constraint_across_b2_columns": [
        "ALTER TABLE fights ADD CONSTRAINT chk_extra_cols CHECK (finish_round IS NULL OR finish_round >= 0)"],
    "E5_multicolumn_index_mixing_legacy_and_b2": ["CREATE INDEX ix_extra_mix ON fighters (name, primary_division)"],
    "E6_trigger_on_b2_column": [
        "CREATE FUNCTION trg_noop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$",
        "CREATE TRIGGER trg_extra BEFORE UPDATE OF career_block_basis ON fighters FOR EACH ROW EXECUTE FUNCTION trg_noop()"],
    "E7_extended_statistics": ["CREATE STATISTICS st_extra ON sex, sex_basis FROM fighters"],
    "E8_column_option": ["ALTER TABLE fighters ALTER COLUMN sex SET (n_distinct = 5)"],
    "E9_inherited_column_option": ["ALTER TABLE fights ALTER COLUMN division_std SET (n_distinct_inherited = -0.5)"],
    "E10_statistics_target": ["ALTER TABLE fighters ALTER COLUMN source_provenance SET STATISTICS 42"],
    "E11_storage_mode": ["ALTER TABLE fighters ALTER COLUMN source_provenance SET STORAGE PLAIN"],
    "E12_compression": ["ALTER TABLE fighters ALTER COLUMN source_provenance SET COMPRESSION pglz"],
}


def extra_fingerprint(engine):
    """Definitions of independently created objects + every row value, for exact comparison."""
    with engine.connect() as c:
        out = {
            "indexes": c.execute(text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1")).all(),
            "constraints": c.execute(text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1")).all(),
            "defaults": c.execute(text("SELECT adrelid::regclass::text, adnum, pg_get_expr(adbin, adrelid) FROM pg_attrdef WHERE adrelid IN ('public.fighters'::regclass,'public.fights'::regclass) ORDER BY 1,2")).all(),
            "views": c.execute(text("SELECT viewname, definition FROM pg_views WHERE schemaname='public' ORDER BY 1")).all(),
            "triggers": c.execute(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1")).all(),
            "stats": c.execute(text("SELECT stxname FROM pg_statistic_ext ORDER BY 1")).all(),
            "column_options": c.execute(text("SELECT attrelid::regclass::text, attname, attoptions::text, attstattarget, attstorage::text, attcompression::text FROM pg_attribute WHERE attrelid IN ('public.fighters'::regclass,'public.fights'::regclass) AND attnum > 0 ORDER BY 1,2")).all(),
            "fighters": c.execute(text("SELECT md5(f::text) FROM fighters f ORDER BY id")).all(),
            "fights": c.execute(text("SELECT md5(f::text) FROM fights f ORDER BY id")).all(),
        }
        c.rollback()
    return out


@pytest.mark.parametrize("case", sorted(EXTRA))
@pytest.mark.parametrize("allow", [False, True])
def test_rollback_refused_when_unowned_objects_depend_on_b2_columns(pg, case, allow):
    b2s.apply_forward(pg)
    run(pg, "; ".join(EXTRA[case]) if "$$" not in " ".join(EXTRA[case]) else EXTRA[case][0])
    if "$$" in " ".join(EXTRA[case]):
        run(pg, EXTRA[case][1])
    before_schema, before_extra = snap(pg), extra_fingerprint(pg)
    st = state(pg)
    assert st["status"] == "INCONSISTENT"
    assert any(i.startswith(("UNOWNED_DEPENDENCY", "UNOWNED_COLUMN_ATTRIBUTE")) for i in st["issues"]), st["issues"]
    with pytest.raises(b2s.MigrationError, match="UNOWNED_(DEPENDENCY|COLUMN_ATTRIBUTE)"):
        b2s.apply_rollback(pg, allow_data_loss=allow)             # --allow-data-loss must NOT override
    assert snap(pg) == before_schema                               # every B2 column still present
    assert extra_fingerprint(pg) == before_extra                   # independent objects + row values untouched
    assert state(pg)["new_columns_present"] == 28


def test_unowned_dependency_reason_is_specific(pg):
    b2s.apply_forward(pg)
    run(pg, "CREATE INDEX ix_extra_sex ON fighters (sex)")
    run(pg, "ALTER TABLE fighters ADD CONSTRAINT chk_extra_sex CHECK (sex IN ('M','F'))")
    run(pg, "ALTER TABLE fighters ALTER COLUMN sex SET DEFAULT 'M'")
    issues = state(pg)["issues"]
    assert "UNOWNED_COLUMN_ATTRIBUTE:fighters.sex:default" in issues
    assert any(re.match(r"UNOWNED_DEPENDENCY:fighters\.sex:index ix_extra_sex:", i) for i in issues)
    assert any(re.match(r"UNOWNED_DEPENDENCY:fighters\.sex:constraint chk_extra_sex", i) for i in issues)


def test_clean_b2_schema_has_exactly_the_two_owned_dependents(pg):
    b2s.apply_forward(pg)
    st = state(pg)
    assert st["status"] == "APPLIED" and st["issues"] == []
    assert st["owned_dependents"] == ["fighters.source_fighter_url->index ix_fighters_source_fighter_url",
                                      "fights.source_fight_url->index uq_fights_source_fight_url"]


def test_F_clean_rollback_restores_baseline_and_reapplies(pg):
    before = snap(pg)
    with pg.connect() as c:
        sums0 = rh.full_checksums(c, before, {})
        c.rollback()
    b2s.apply_forward(pg)
    out = b2s.apply_rollback(pg)                                   # no allow flag, clean schema
    assert out["after"] == "LEGACY" and snap(pg) == before
    with pg.connect() as c:
        sums2 = rh.full_checksums(c, snap(pg), {})
        c.rollback()
    assert all(sums0[t]["per_row"] == sums2[t]["per_row"] and sums0[t]["physical"] == sums2[t]["physical"] for t in sums0)
    assert b2s.apply_forward(pg)["after"] == "APPLIED"


def test_rollback_still_refuses_populated_b2_data_even_when_schema_is_clean(pg):
    b2s.apply_forward(pg)
    run(pg, "UPDATE fighters SET sex = 'M' WHERE id = (SELECT min(id) FROM fighters)")
    with pytest.raises(b2s.MigrationError, match="would delete B2 data"):
        b2s.apply_rollback(pg)
    assert b2s.apply_rollback(pg, allow_data_loss=True)["after"] == "LEGACY"


def test_unrelated_extra_object_on_legacy_columns_does_not_block_and_survives_roundtrip(pg):
    run(pg, "CREATE INDEX ix_unrelated_name ON fighters (wins)")
    run(pg, "ALTER TABLE fighters ADD CONSTRAINT chk_unrelated CHECK (wins >= 0)")
    b2s.apply_forward(pg)
    b2s.apply_rollback(pg)
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname='ix_unrelated_name'")).scalar() == 1
        assert c.execute(text("SELECT count(*) FROM pg_constraint WHERE conname='chk_unrelated'")).scalar() == 1
        c.rollback()


def test_object_fingerprint_guard_rolls_back_an_unexpected_implicit_change(pg, monkeypatch):
    """Defence in depth: if the SQL itself touched a non-B2 object, the transaction is rolled back."""
    run(pg, "CREATE INDEX ix_unrelated_name ON fighters (wins)")
    real = b2s.load_sql
    monkeypatch.setattr(b2s, "load_sql", lambda d, m=None: real(d, m) + "\nDROP INDEX public.ix_unrelated_name;\n")
    before = snap(pg)
    with pytest.raises(b2s.MigrationError, match="outside the B2 manifest"):
        b2s.apply_forward(pg)
    assert snap(pg) == before


# =========================================================================== #
# R2 — P1-A: the verified connection is the mutation connection                #
# =========================================================================== #
import psycopg2  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

OVERRIDE = "engine overrides how it connects"


def alternating_admin(admin_url, first="127.0.0.1", second="127.0.0.2"):
    """Codex's reproduction: every new connection goes to the other address."""
    opened = []

    def creator():
        host = (first, second)[len(opened) % 2]
        opened.append(host)
        return psycopg2.connect(host=host, port=admin_url.port or 5432, user=admin_url.username,
                                password=admin_url.password or None, dbname=admin_url.database)

    return create_engine(admin_url, creator=creator, poolclass=NullPool, isolation_level="AUTOCOMMIT"), opened


def require_second_loopback(admin_url):
    try:
        psycopg2.connect(host="127.0.0.2", port=admin_url.port or 5432, user=admin_url.username,
                         password=admin_url.password or None, dbname=admin_url.database,
                         connect_timeout=3).close()
    except psycopg2.OperationalError:
        pytest.skip("server does not listen on 127.0.0.2 (start it with listen_addresses=127.0.0.1,127.0.0.2)")


@pytest.fixture()
def admin():
    engine, url = rh.admin_engine()
    yield engine, url
    engine.dispose()


def test_alternating_nullpool_create_refused_and_nothing_created(admin):
    engine, url = admin
    bad, opened = alternating_admin(url)
    before = sciphr_dbs(engine)
    with pytest.raises(b2s.TargetRefused, match=OVERRIDE):
        rh.create_disposable_db(bad, url)
    assert opened == [] and sciphr_dbs(engine) == before


def test_alternating_nullpool_drop_refused_and_database_retained(pg, admin):
    engine, url = admin
    bad, opened = alternating_admin(url)
    before = sciphr_dbs(engine)
    with pytest.raises(b2s.TargetRefused, match=OVERRIDE):
        rh.drop_disposable_db(bad, pg.url.database)
    assert opened == [] and sciphr_dbs(engine) == before and pg.url.database in before
    assert state(pg)["status"] == "LEGACY"


def test_binding_alone_refuses_a_redirected_address(pg, admin, monkeypatch):
    """Second layer on its own: the connection acquired is the 127.0.0.2 one."""
    engine, url = admin
    require_second_loopback(url)
    monkeypatch.setattr(b2s, "verify_connect_path", lambda e: None)
    before = sciphr_dbs(engine)
    for action in (lambda e: rh.create_disposable_db(e, url),
                   lambda e: rh.drop_disposable_db(e, pg.url.database)):
        bad, opened = alternating_admin(url, first="127.0.0.2", second="127.0.0.1")
        with pytest.raises(b2s.TargetRefused, match=r"differ from the validated URL|not loopback"):
            action(bad)
        assert opened == ["127.0.0.2"]
    assert sciphr_dbs(engine) == before


def test_create_and_drop_mutate_on_the_connection_that_was_verified(admin, monkeypatch):
    """With the first layer off, a second connection would go to 127.0.0.2: there must be none."""
    engine, url = admin
    monkeypatch.setattr(b2s, "verify_connect_path", lambda e: None)
    before = sciphr_dbs(engine)
    one, opened = alternating_admin(url)
    name, _ = rh.create_disposable_db(one, url, prefix="sciphr_test")
    assert opened == ["127.0.0.1"]
    two, opened = alternating_admin(url)
    rh.drop_disposable_db(two, name)
    assert opened == ["127.0.0.1"] and sciphr_dbs(engine) == before


@pytest.fixture()
def victim(admin):
    """A second disposable database standing in for the protected one."""
    engine, url = admin
    name, vurl = rh.create_disposable_db(engine, url, prefix="sciphr_test")
    v = create_engine(vurl)
    rh.build_legacy_schema(v)
    rh.seed_synthetic(v)
    yield v
    v.dispose()
    rh.drop_disposable_db(engine, name)


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("layer", ["connect_path", "binding"])
def test_dbname_override_to_protected_database_is_refused(pg, victim, monkeypatch, layer, applied):
    if applied:                                       # so that an unguarded rollback WOULD succeed
        b2s.apply_forward(victim)
    redirected = create_engine(pg.url, connect_args={"dbname": victim.url.database})
    env = {"DATABASE_URL": render(victim.url)}
    match = OVERRIDE
    if layer == "binding":
        monkeypatch.setattr(b2s, "verify_connect_path", lambda e: None)
        match = r"differ from the validated URL \(dbname\)"
    before = snap(victim), snap(pg)
    try:
        for fn in (lambda: b2s.status(redirected, environ=env),
                   lambda: b2s.apply_forward(redirected, environ=env),
                   lambda: b2s.apply_rollback(redirected, environ=env),
                   lambda: b2s.apply_rollback(redirected, allow_data_loss=True, environ=env),
                   lambda: rh.build_legacy_schema(redirected, env),
                   lambda: rh.seed_synthetic(redirected, env),
                   lambda: rh.behaviour_checks(redirected, env)):
            with pytest.raises(b2s.TargetRefused, match=match):
                fn()
    finally:
        redirected.dispose()
    assert (snap(victim), snap(pg)) == before


@pytest.mark.parametrize("kwargs", [
    {"connect_args": {"host": "127.0.0.2"}}, {"connect_args": {"hostaddr": "127.0.0.2"}},
    {"connect_args": {"port": 1}}, {"connect_args": {"options": "-c search_path=pg_temp"}},
    {"connect_args": {"dsn": "dbname=postgres"}}, {"connect_args": {"service": "prod"}}])
def test_every_connect_args_override_is_refused_without_connecting(pg, kwargs):
    bad = create_engine(pg.url, **kwargs)
    before = snap(pg)
    for fn in (b2s.status, b2s.apply_forward, b2s.apply_rollback):
        with pytest.raises(b2s.TargetRefused, match=OVERRIDE):
            fn(bad)
    assert snap(pg) == before


def test_do_connect_hook_is_refused(pg):
    hooked = create_engine(pg.url)
    event.listen(hooked, "do_connect", lambda *a: None)
    with pytest.raises(b2s.TargetRefused, match=OVERRIDE):
        b2s.apply_forward(hooked)
    assert state(pg)["status"] == "LEGACY"


def test_effective_identity_is_compared_with_protected_urls(pg):
    """The check on the live connection, independent of the URL-text gate."""
    for var in b2s.PROTECTED_ENV_VARS:
        with pg.connect() as c:
            with pytest.raises(b2s.TargetRefused, match=f"same database as {var}"):
                b2s.verify_bound_connection(c, pg.url, {var: render(url_of(pg, host="localhost"))})


def test_valid_local_connection_create_up_down_drop(admin):
    engine, url = admin
    before = sciphr_dbs(engine)
    name, durl = rh.create_disposable_db(engine, url, prefix="sciphr_test")
    db = create_engine(durl)
    try:
        rh.build_legacy_schema(db)
        assert b2s.apply_forward(db)["after"] == "APPLIED"
        assert b2s.apply_rollback(db)["after"] == "LEGACY"
        assert b2s.apply_forward(db)["after"] == "APPLIED"
    finally:
        db.dispose()
        rh.drop_disposable_db(engine, name)
    assert sciphr_dbs(engine) == before


# =========================================================================== #
# R2 — P1-B: internal column options on the real server                        #
# =========================================================================== #

def b2_options(engine):
    with engine.connect() as c:
        version = int(c.execute(text("SELECT current_setting('server_version_num')")).scalar())
        rows = c.execute(text("SELECT attname, attoptions FROM pg_attribute WHERE attrelid = "
                              "'public.fighters'::regclass AND attname = ANY(:n)"), {"n": NEW["fighters"]}).all()
        c.rollback()
    return version, dict(rows)


def test_clean_columns_pass_with_whatever_this_server_writes_into_attoptions(pg):
    b2s.apply_forward(pg)
    version, options = b2_options(pg)
    assert len(options) == 13
    for value in options.values():
        if version >= 170000:                    # observed on 17.12; absent on 16.2
            assert value is None or (len(value) == 1 and re.fullmatch(r"pg_attver=[0-9]+", value[0])), value
        else:
            assert value is None
    assert state(pg)["status"] == "APPLIED" and state(pg)["issues"] == []


def test_ddl_cannot_forge_or_change_the_internal_option(pg):
    b2s.apply_forward(pg)
    version, before = b2_options(pg)
    try:
        run(pg, "ALTER TABLE fighters ALTER COLUMN sex SET (pg_attver = 1)")
    except Exception as exc:                     # noqa: BLE001  (16: unrecognized parameter)
        assert version < 170000 and "unrecognized parameter" in str(exc)
    assert b2_options(pg)[1] == before           # 17: accepted but ignored
    with pytest.raises(Exception, match="unrecognized parameter"):
        run(pg, "ALTER TABLE fighters ALTER COLUMN sex SET (pg_other = 1)")


def test_user_option_beside_the_internal_one_is_refused_then_allowed_once_reset(pg):
    b2s.apply_forward(pg)
    run(pg, "ALTER TABLE fighters ALTER COLUMN sex SET (n_distinct = 5)")
    assert state(pg)["issues"] == ["UNOWNED_COLUMN_ATTRIBUTE:fighters.sex:options"]
    run(pg, "ALTER TABLE fighters ALTER COLUMN sex RESET (n_distinct)")
    assert b2s.apply_rollback(pg)["after"] == "LEGACY"


# =========================================================================== #
# R3 — statistics target, storage mode and compression on every B2 column      #
# =========================================================================== #

TOASTABLE = {"text", "jsonb", "character"}          # only these accept a non-PLAIN storage or compression


def column_settings():
    for table, cols in M["new_columns"].items():
        for c in cols:
            yield table, c["name"], "statistics", "SET STATISTICS 42", "SET STATISTICS -1"
            if c["data_type"] in TOASTABLE:
                yield table, c["name"], "storage", "SET STORAGE PLAIN", "SET STORAGE EXTENDED"
                yield table, c["name"], "compression", "SET COMPRESSION pglz", "SET COMPRESSION default"


def test_each_setting_on_each_b2_column_is_detected_and_reversible(pg):
    b2s.apply_forward(pg)
    assert state(pg)["status"] == "APPLIED" and state(pg)["issues"] == []      # clean defaults, all 28 columns
    seen = []
    for table, column, label, change, undo in column_settings():
        run(pg, f"ALTER TABLE {table} ALTER COLUMN {column} {change}")
        st = state(pg)
        assert st["status"] == "INCONSISTENT", (table, column, label)
        assert st["issues"] == [f"UNOWNED_COLUMN_ATTRIBUTE:{table}.{column}:{label}"]
        run(pg, f"ALTER TABLE {table} ALTER COLUMN {column} {undo}")
        assert state(pg)["status"] == "APPLIED", (table, column, label)
        seen.append(label)
    assert (seen.count("statistics"), seen.count("storage"), seen.count("compression")) == (28, 19, 19)
    assert b2s.apply_rollback(pg)["after"] == "LEGACY"
    assert b2s.apply_forward(pg)["after"] == "APPLIED"


@pytest.mark.parametrize("label,change", [("statistics", "SET STATISTICS 42"), ("storage", "SET STORAGE PLAIN"),
                                          ("compression", "SET COMPRESSION pglz")])
def test_rollback_refusal_keeps_setting_and_data_with_either_flag(pg, label, change):
    b2s.apply_forward(pg)
    run(pg, f"ALTER TABLE fighters ALTER COLUMN source_provenance {change}")
    run(pg, "UPDATE fighters SET source_provenance = 'kept'")               # populated: the flag still must not help
    before = snap(pg), extra_fingerprint(pg)
    for allow in (False, True):
        with pytest.raises(b2s.MigrationError, match=f"UNOWNED_COLUMN_ATTRIBUTE:fighters.source_provenance:{label}"):
            b2s.apply_rollback(pg, allow_data_loss=allow)
    assert (snap(pg), extra_fingerprint(pg)) == before


def test_settings_on_legacy_columns_do_not_block(pg):
    run(pg, "ALTER TABLE fighters ALTER COLUMN name SET STATISTICS 42")
    b2s.apply_forward(pg)
    assert b2s.apply_rollback(pg)["after"] == "LEGACY"
