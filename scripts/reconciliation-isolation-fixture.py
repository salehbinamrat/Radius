"""Isolated synthetic accounting test, called only by accounting-smoke.sh."""
import json
import os
import re
import selectors
import subprocess
import sys
from contextlib import contextmanager

API = "http://127.0.0.1:8080/api/lab-accounts"
USER_RE = re.compile(r"lab_[a-f0-9]{12}")
a, b = sys.argv[1:]
if not USER_RE.fullmatch(a) or not USER_RE.fullmatch(b) or a == b:
    raise SystemExit("Invalid independent fixture users")

PSQL = ["docker", "compose", "exec", "-T", "db", "psql", "-X", "-qAt",
        "-v", "ON_ERROR_STOP=1", "-U", "radius", "-d", "radius",
        "-v", f"a={a}", "-v", f"b={b}"]

# Static SQL and psql-quoted variables. No interpolated SQL from API data.
INSERT = """
INSERT INTO radacct
 (acctsessionid,acctuniqueid,username,nasipaddress,acctstarttime,acctupdatetime,
  acctstoptime,acctsessiontime,acctinputoctets,acctoutputoctets)
SELECT 'reconcile-shared-key',md5(u||'-reconcile-isolation-'||n),u,'192.0.2.248'::inet,
 '2020-01-01 00:00:00+00'::timestamptz,'2020-01-01 00:01:00+00'::timestamptz,
 '2020-01-01 00:01:00+00'::timestamptz,60,up,down
FROM (VALUES (:'a',1,10,20),(:'b',1,100,200),(:'b',2,100,200)) f(u,n,up,down);
"""
SECOND_A = """
INSERT INTO radacct
 (acctsessionid,acctuniqueid,username,nasipaddress,acctstarttime,acctupdatetime,
  acctstoptime,acctsessiontime,acctinputoctets,acctoutputoctets)
SELECT acctsessionid,md5(:'a'||'-reconcile-isolation-2'),username,nasipaddress,
 acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,acctinputoctets,acctoutputoctets
FROM radacct WHERE username=:'a' AND acctuniqueid=md5(:'a'||'-reconcile-isolation-1');
"""
DELETE = """
DELETE FROM radacct WHERE username IN (:'a',:'b')
 AND nasipaddress='192.0.2.248'::inet AND acctsessionid='reconcile-shared-key'
 AND acctuniqueid IN (md5(:'a'||'-reconcile-isolation-1'),md5(:'a'||'-reconcile-isolation-2'),
                      md5(:'b'||'-reconcile-isolation-1'),md5(:'b'||'-reconcile-isolation-2'));
"""

def sql(statement):
    subprocess.run(PSQL, input=statement, text=True, check=True,
                   stdout=subprocess.DEVNULL, timeout=20)

def get(user, endpoint):
    raw = subprocess.check_output(
        ["curl", "-fsS", "--max-time", "10", "-u",
         os.environ["ADMIN_USER"] + ":" + os.environ["ADMIN_PASSWORD"],
         f"{API}/{user}/{endpoint}"], timeout=15)
    r = json.loads(raw)
    assert r["username"] == user, "Response account mismatch"
    assert r["billingVerified"] is False and r["quotaEnforced"] is False
    return r

def verify(user, groups, up, down, sessions):
    r = get(user, "reconciliation")
    assert r["labOnly"] is True and r["reconciliationApplied"] is False
    assert r["hasMore"] is False and r["limit"] == 100
    assert r["overlapIdentities"] == [] and r["overlapHasMore"] is False
    assert len(r["groups"]) == groups, "Unexpected account candidate count"
    if groups:
        g = r["groups"][0]
        assert g["sessionId"] == "reconcile-shared-key"
        assert g["rows"] == 2 and g["openRows"] == 0 and g["anomalousRows"] == 0
        assert g["evidence"] == "identical-closed-snapshots"
        # A has two original control sessions (1000/3000) outside this group.
        assert g["rawUploadBytes"] == up - (1000 if user == a else 0)
        assert g["rawDownloadBytes"] == down - (3000 if user == a else 0)
    usage = get(user, "usage")
    assert (usage["sessions"],usage["duplicateCandidateGroups"],
            usage["uploadBytes"],usage["downloadBytes"],usage["totalBytes"]) == (
                sessions,groups,up,down,up+down), "Unexpected raw account usage"
    assert usage["reportIsFinal"] is (groups == 0)

@contextmanager
def pending_insert():
    # Keep the writer transaction open until the HTTP reads finish.
    # A marker emitted by psql proves the INSERT has already executed.
    with subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            proc.stdin.write(("BEGIN;\n" + SECOND_A + "\n\\echo FIXTURE_READY\n").encode())
            proc.stdin.flush()
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                assert sel.select(timeout=15), "Writer readiness timeout"
                assert proc.stdout.readline().strip() == b"FIXTURE_READY", "Writer not ready"
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)

def finish(proc, statement):
    out, _ = proc.communicate((statement + "\n").encode(), timeout=15)
    assert proc.returncode == 0 and not out.strip(), "Transaction completion failed"

try:
    sql(INSERT)
    verify(a, 0, 1010, 3020, 3)
    verify(b, 1, 200, 400, 2)
    print("ACCOUNTING_RECONCILIATION_ISOLATION_PASS shared_key=true accounts=2")
    with pending_insert() as writer:
        verify(a, 0, 1010, 3020, 3)
        verify(b, 1, 200, 400, 2)
        finish(writer, "ROLLBACK;")
    verify(a, 0, 1010, 3020, 3)
    with pending_insert() as writer:
        verify(a, 0, 1010, 3020, 3)
        finish(writer, "COMMIT;")
    verify(a, 1, 1020, 3040, 4)
    verify(b, 1, 200, 400, 2)
    print("ACCOUNTING_RECONCILIATION_MVCC_PASS uncommitted_hidden=true rollback=true commit=true")
finally:
    sql(DELETE)
