"""Regression tests for db/h12_2c/h12-2c_apply.sql and h12-2c_undo.sql on a throwaway local cluster.
Verdicts come from the CATALOG, never from exit codes or printed text.

REQUIREMENT: set SCIPHR_TEST_PG_BIN to a PostgreSQL 17 bin folder (initdb, pg_ctl, psql).  Without it
every database test is reported SKIPPED, "NOT RUN": a skip is not a pass.  The cluster is created and
deleted by these tests and listens on 127.0.0.1 only."""
import hashlib
import os
import shutil
import socket
import subprocess
import tempfile

import psycopg2
import pytest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "db", "h12_2c")
BIN = os.environ.get("SCIPHR_TEST_PG_BIN")
# the independently reviewed bytes; changing a script means a new review and a new value here
REVIEWED_SHA256 = {"apply": "d3f5a9818efcfcfef4331a3a15fc18ef8ac453a5ceabea2ecc2fff23277dbef4",
                   "undo": "f8c5a0ccb14abe459aebabf694ca558dad27f85d3f529ede4b44edaa3d68b724"}
ENV = {k: v for k, v in os.environ.items() if not k.startswith("PG") and k != "DATABASE_URL"}
SCRIPTS = {"apply": os.path.join(HERE, "h12-2c_apply.sql"), "undo": os.path.join(HERE, "h12-2c_undo.sql")}
HARDEN = ("ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
          "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated")
OPEN = ("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO anon, authenticated",
        "ALTER DEFAULT PRIVILEGES FOR ROLE postgres GRANT EXECUTE ON FUNCTIONS TO PUBLIC")

# every value that is not exactly "1"  (None = variable not given)
NOT_ONE = [None, "", "0", "false", "true", "yes", "no", "on", "off", "t", "f", "y", "2", "-1", "01", "10", "11", "1.0",
           " 1", "1 ", "\t1", "1\n", "'1'", '"1"', "=1", "1=1", "1;", "1; COMMIT", "1' OR '1'='1", "x'; COMMIT; --",
           "do_commit", ":do_commit", "\\echo 1", "$(echo 1)", "null"]


class Server:
    def __init__(self, work):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.data = os.path.join(work, "data")
        subprocess.run([os.path.join(BIN, "initdb"), "-D", self.data, "-U", "boot", "-A", "trust", "-E", "UTF8"],
                       check=True, capture_output=True, env=ENV)
        self.ctl("-l", os.path.join(work, "log"), "-o", f"-p {self.port} -c listen_addresses=127.0.0.1 -c unix_socket_directories=", "-w", "start")
        # non-superuser postgres with the same function defaults production recorded
        self.sql("CREATE ROLE postgres LOGIN CREATEROLE CREATEDB BYPASSRLS", "CREATE ROLE other_admin LOGIN SUPERUSER",
                 "CREATE ROLE anon", "CREATE ROLE authenticated", "CREATE ROLE service_role",
                 "GRANT ALL ON SCHEMA public TO postgres", "CREATE SCHEMA extensions AUTHORIZATION postgres",
                 "CREATE SCHEMA storage AUTHORIZATION postgres", "CREATE SCHEMA other AUTHORIZATION postgres",
                 *(f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA {s} "
                   "GRANT EXECUTE ON FUNCTIONS TO postgres, anon, authenticated, service_role" for s in ("public", "storage")),
                 "CREATE FUNCTION public.existing() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                 "ALTER FUNCTION public.existing() OWNER TO postgres")
        self.sql("CREATE DATABASE elsewhere TEMPLATE postgres", db="template1")
        self.start = self.snapshot()
        self.sql(*HARDEN)
        self.hardened = self.snapshot()
        self.sql(*OPEN)
        assert self.snapshot() == self.start != self.hardened

    def ctl(self, *args):
        subprocess.run([os.path.join(BIN, "pg_ctl"), "-D", self.data, *args], check=True, env=ENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def connect(self, user="boot", db="postgres"):
        return psycopg2.connect(host="127.0.0.1", port=self.port, user=user, dbname=db)

    def sql(self, *statements, db="postgres"):
        c = self.connect(db=db)
        c.autocommit = True
        try:
            for s in statements:
                c.cursor().execute(s)
        finally:
            c.close()

    def snapshot(self, db="postgres"):
        """All default privileges (ACL order ignored) and every function's ACL."""
        c = self.connect(db=db)
        try:
            cur = c.cursor()
            cur.execute("SELECT defaclrole::regrole::text, defaclnamespace::regnamespace::text, defaclobjtype::text, "
                        "ARRAY(SELECT x::text FROM unnest(defaclacl) x ORDER BY 1) FROM pg_default_acl ORDER BY 1, 2, 3")
            defaults = cur.fetchall()
            cur.execute("SELECT oid::regprocedure::text, proacl::text FROM pg_proc ORDER BY oid")
            return defaults, cur.fetchall()
        finally:
            c.close()

    def at(self, wanted):
        """Put the database in the 'start' or 'hardened' state."""
        if self.snapshot() != getattr(self, wanted):
            self.sql(*(HARDEN if wanted == "hardened" else OPEN))
        assert self.snapshot() == getattr(self, wanted)

    def psql(self, script, *options, user="postgres", db="postgres"):
        subprocess.run([os.path.join(BIN, "psql"), "-X", "-h", "127.0.0.1", "-p", str(self.port), "-U", user, "-d", db,
                        *options, "-f", SCRIPTS[script]], capture_output=True, env=ENV, timeout=60)


@pytest.fixture(scope="module")
def server():
    if not BIN:
        pytest.skip("NOT RUN: set SCIPHR_TEST_PG_BIN to a PostgreSQL 17 bin folder to test the H12-2C scripts")
    version = subprocess.run([os.path.join(BIN, "initdb"), "--version"], capture_output=True, text=True, check=True).stdout
    assert " 17." in version, f"PostgreSQL 17 is required, found: {version.strip()}"
    work = tempfile.mkdtemp(prefix="h12_test_")
    srv = None
    try:
        srv = Server(work)
        yield srv
    finally:
        if srv:
            srv.ctl("-m", "fast", "-w", "stop")
        shutil.rmtree(work, ignore_errors=True)


ENDS = {"apply": ("start", "hardened"), "undo": ("hardened", "start")}


@pytest.mark.parametrize("script", ["apply", "undo"])
@pytest.mark.parametrize("value", NOT_ONE, ids=repr)
def test_anything_but_the_exact_string_1_rolls_back(server, script, value):
    before, _ = ENDS[script]
    server.at(before)
    server.psql(script, *([] if value is None else ["-v", f"do_commit={value}"]))
    assert server.snapshot() == getattr(server, before)


@pytest.mark.parametrize("script", ["apply", "undo"])
@pytest.mark.parametrize("options", [
    ["-v", "do_commit"],                                  # no "=": psql unsets the variable
    ["-v", "DO_COMMIT=1"], ["-v", "do_commit_=1"],        # a different name
    ["-v", "commit_ok=true"], ["-v", "commit_ok=1"],      # the internal flag cannot be preset
    ["-v", "commit_ok=true", "-v", "do_commit=0"],
    ["-v", "do_commit=1", "-v", "do_commit=0"],           # the last one wins
    ["-v", "do_commit=1", "-v", "do_commit"],
    ["-1"], ["-1", "-v", "do_commit=0"], ["-v", "AUTOCOMMIT=off"], ["-v", "AUTOCOMMIT=off", "-v", "do_commit=0"],
    ["-v", "ON_ERROR_STOP=0"],
], ids=" ".join)
def test_other_ways_of_invoking_it_roll_back(server, script, options):
    before, _ = ENDS[script]
    server.at(before)
    server.psql(script, *options)
    assert server.snapshot() == getattr(server, before)


@pytest.mark.parametrize("script", ["apply", "undo"])
@pytest.mark.parametrize("options", [["-v", "do_commit=1"], ["--set=do_commit=1"], ["-v", "do_commit=0", "-v", "do_commit=1"],
                                     ["-1", "-v", "do_commit=1"], ["-v", "AUTOCOMMIT=off", "-v", "do_commit=1"]], ids=" ".join)
def test_exactly_1_commits(server, script, options):
    before, after = ENDS[script]
    server.at(before)
    server.psql(script, *options)
    assert server.snapshot() == getattr(server, after)


# --- the other safeguards, each with do_commit=1 so that only the safeguard prevents the change ---

@pytest.mark.parametrize("script", ["apply", "undo"])
def test_wrong_role_changes_nothing(server, script):
    before, _ = ENDS[script]
    server.at(before)
    server.psql(script, "-v", "do_commit=1", user="other_admin")
    assert server.snapshot() == getattr(server, before)


@pytest.mark.parametrize("script", ["apply", "undo"])
def test_wrong_database_changes_nothing(server, script):
    if script == "undo":
        server.sql(*HARDEN, db="elsewhere")
    before = server.snapshot("elsewhere")
    server.psql(script, "-v", "do_commit=1", db="elsewhere")
    assert server.snapshot("elsewhere") == before
    if script == "undo":
        server.sql(*OPEN, db="elsewhere")


@pytest.mark.parametrize("script", ["apply", "undo"])
def test_unexpected_starting_state_changes_nothing(server, script):
    before, _ = ENDS[script]
    server.at(before)
    server.sql("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA extensions GRANT EXECUTE ON FUNCTIONS TO anon")
    try:
        drifted = server.snapshot()
        server.psql(script, "-v", "do_commit=1")
        assert server.snapshot() == drifted
    finally:
        server.sql("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA extensions REVOKE EXECUTE ON FUNCTIONS FROM anon")


SABOTAGE = {
    "existing_function": "REVOKE EXECUTE ON FUNCTION public.existing() FROM PUBLIC",
    "unrelated_default": "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA other GRANT SELECT ON TABLES TO anon",
}


@pytest.mark.parametrize("script", ["apply", "undo"])
@pytest.mark.parametrize("kind", sorted(SABOTAGE))
def test_fingerprint_safeguards_abort_if_something_else_changes(server, script, kind):
    """An event trigger makes an extra change during the script; the whole transaction must be undone."""
    before, _ = ENDS[script]
    server.at(before)
    server.sql("CREATE FUNCTION other.sabotage() RETURNS event_trigger LANGUAGE plpgsql AS $f$ BEGIN "
               "IF current_setting('t.busy', true) IS DISTINCT FROM '1' THEN PERFORM set_config('t.busy', '1', true); "
               f"EXECUTE '{SABOTAGE[kind]}'; END IF; END $f$",
               "CREATE EVENT TRIGGER sabotage ON ddl_command_end WHEN TAG IN ('ALTER DEFAULT PRIVILEGES') "
               "EXECUTE FUNCTION other.sabotage()")
    try:
        armed = server.snapshot()
        server.psql(script, "-v", "do_commit=1")
        assert server.snapshot() == armed
    finally:
        server.sql("DROP EVENT TRIGGER sabotage", "DROP FUNCTION other.sabotage()")


@pytest.mark.parametrize("script", ["apply", "undo"])
def test_lock_timeout_leaves_the_catalog_unchanged(server, script):
    before, _ = ENDS[script]
    server.at(before)
    holder = server.connect()
    try:
        # touch the row the script must update, and keep the transaction open
        cur = holder.cursor()
        cur.execute("ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO other_admin")
        server.psql(script, "-v", "do_commit=1")
    finally:
        holder.rollback()
        holder.close()
    assert server.snapshot() == getattr(server, before)


def test_safeguard_text_is_present_in_both_scripts():
    for path in SCRIPTS.values():
        sql = open(path, encoding="utf-8").read()
        for needle in ("\\set ON_ERROR_STOP on", "lock_timeout = '5s'", "statement_timeout = '30s'",
                       "current_user <> 'postgres' OR session_user <> 'postgres'", "current_database() <> 'postgres'",
                       "starting default privileges are not the reviewed ones", "an existing function changed",
                       "an unrelated default privilege changed", "SELECT :'do_commit' = '1' AS commit_ok \\gset"):
            assert needle in sql, (path, needle)


def test_scripts_are_byte_for_byte_the_reviewed_ones():
    for name, path in SCRIPTS.items():
        with open(path, "rb") as fh:
            assert hashlib.sha256(fh.read()).hexdigest() == REVIEWED_SHA256[name], name
