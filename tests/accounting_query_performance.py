"""Measure the real session query, without a hardware-dependent CI SLA."""
import json
from datetime import datetime, timedelta, timezone
import os
import re
import statistics
import sys
import math
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg2
from radius_secret_input import load_hex

CANDIDATES = (
    "CREATE INDEX idx_perf_session_recent ON public.radacct "
    "((COALESCE(acctupdatetime,acctstarttime)) DESC,radacctid DESC)",
    "CREATE INDEX idx_perf_session_user_recent ON public.radacct "
    "(username,(COALESCE(acctupdatetime,acctstarttime)) DESC,radacctid DESC)",
)

def remove_migrated_indexes_for_baseline(cur):
    # Only called after the disposable DB name and acknowledgement are validated.
    # Production migration 009 is already installed; preserve historical A/B
    # comparability by removing these exact indexes only in this test database.
    cur.execute("DROP INDEX public.idx_app_radacct_recent, public.idx_app_radacct_user_recent")

def seed(cur):
    cur.execute("""
        INSERT INTO app_plans(id,name,upload_kbps,download_kbps)
        VALUES ('11111111-1111-4111-8111-111111111111','performance-fixture',256,1024);
        INSERT INTO app_lab_accounts(username,plan_id)
        SELECT 'lab_'||lpad(to_hex(i),12,'0'),'11111111-1111-4111-8111-111111111111'
        FROM generate_series(0,999) i;
        INSERT INTO radacct(acctsessionid,acctuniqueid,username,nasipaddress,
            acctstarttime,acctupdatetime,acctstoptime,acctinputoctets,acctoutputoctets)
        SELECT 'perf-'||g,md5('performance-'||g),
            'lab_'||lpad(to_hex(CASE WHEN g<=5000 THEN 0 ELSE g%1250 END),12,'0'),
            '10.255.70.21'::inet,
            CASE WHEN g%97=0 THEN NULL ELSE now()-(g/4)*interval '1 second'-interval '1 minute' END,
            CASE WHEN g%97=0 THEN NULL ELSE now()-(g/4)*interval '1 second' END,
            CASE WHEN g%3=0 AND g%97<>0 THEN now()-(g/4)*interval '1 second' ELSE NULL END,
            CASE WHEN g%89=0 THEN -1 ELSE g::bigint*10 END,g::bigint*20
        FROM generate_series(1,100000) g;
        ANALYZE app_lab_accounts;
        ANALYZE radacct;
    """)
    cur.execute("""SELECT count(*),count(*) FILTER (WHERE l.username IS NULL)
        FROM radacct a LEFT JOIN app_lab_accounts l ON l.username=a.username""")
    total,foreign=cur.fetchone()
    assert total==100000 and foreign>10000
    print(f"PERF FIXTURE rows={total} foreign_rows={foreign} registered_accounts=1000",flush=True)

def actual_session_query():
    source=Path("/opt/radius/LabSessionEndpoints.cs").read_text()
    match=re.search(r'const string sql\s*=\s*"""(.*?)"""\s*;',source,re.S)
    if not match:
        raise RuntimeError("Session query source missing")
    return match.group(1).replace("@user","%(user)s").replace("@state","%(state)s").replace("@stale_before","%(stale_before)s")

def actual_usage_query():
    source=Path("/opt/radius/LabUsageEndpoints.cs").read_text()
    matches=re.findall(r'const string sql\s*=\s*"""(.*?)"""\s*;',source,re.S)
    if len(matches)!=1 or matches[0].count("@name")!=1:
        raise RuntimeError("Usage query source missing or ambiguous")
    return matches[0].replace("@name","%(user)s")


def actual_reconciliation_query():
    source=Path("/opt/radius/LabReconciliationEndpoints.cs").read_text()
    matches=re.findall(r'const string sql\s*=\s*"""(.*?)"""\s*;',source,re.S)
    if len(matches)!=1 or matches[0].count("@name")!=1:
        raise RuntimeError("Reconciliation query source missing or ambiguous")
    return matches[0].replace("@name","%(user)s")


def compare_reconciliation(cur):
    # Use the existing 100k disposable fixture, before the usage guard adds
    # its own rows. No candidate index or added data survives this savepoint.
    query=actual_reconciliation_query()
    heavy="lab_000000000000"
    cases=(("reconciliation-heavy",heavy),
           ("reconciliation-typical","lab_000000000001"),
           ("reconciliation-foreign","lab_0000000004e1"),
           ("reconciliation-missing","lab_ffffffffffff"))
    empty=[(None,)*9+('[]',)]
    expected={label: ([] if label.endswith(("foreign","missing")) else empty)
              for label,_ in cases}
    for label,user in cases:
        assert sample(cur,query,{"user":user},label,"clean")==expected[label],label

    cur.execute("SAVEPOINT reconciliation_fixture")
    try:
        # 120 known groups, each with two identical closed snapshots.
        # SQL returns 101 groups (100 visible + sentinel); use an independent
        # fixture expectation rather than the query under test as the oracle.
        cur.execute("""
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,
                acctinputoctets,acctoutputoctets)
            SELECT 'reconcile-perf-'||g,md5('reconcile-perf-'||g||'-'||n),
                %(user)s,'192.0.2.249'::inet,
                '2020-01-01 00:00:00+00'::timestamptz+g*interval '1 second',
                '2020-01-01 00:01:00+00'::timestamptz+g*interval '1 second',
                '2020-01-01 00:01:00+00'::timestamptz+g*interval '1 second',
                60,g,g*2
            FROM generate_series(1,120) g CROSS JOIN generate_series(1,2) n
        """,{"user":heavy})
        assert cur.rowcount==240
        cur.execute("ANALYZE public.radacct")
        cur.execute("SELECT count(*) FROM public.radacct")
        assert cur.fetchone()==(100240,)
        cur.execute(actual_usage_query(),{"user":heavy})
        assert cur.fetchone()[8]==120,"Full candidate count differs"
        results={}
        for label,user in cases:
            result=sample(cur,query,{"user":user},label,"duplicates-current")
            if user==heavy:
                assert len(result)==101,"Sentinel limit differs"
                for row,g in zip(result,range(120,19,-1)):
                    assert row[0] in ("192.0.2.249/32","192.0.2.249")
                    assert row[1]=="reconcile-perf-"+str(g)
                    assert row[3:9]==(2,0,0,2*g,4*g,True) and json.loads(row[9])==[],"Candidate projection differs"
                assert all(result[i][2]>result[i+1][2] for i in range(100))
            else:
                assert result==expected[label],"Account scope differs"
            results[label]=result

        cur.execute("SAVEPOINT reconciliation_index_trial")
        try:
            started=time.perf_counter()
            cur.execute("""
                CREATE INDEX idx_perf_reconciliation_candidate ON public.radacct
                    (username,nasipaddress,acctsessionid,acctstarttime)
                WHERE nasipaddress IS NOT NULL
                  AND acctsessionid IS NOT NULL AND acctsessionid <> ''
                  AND acctstarttime IS NOT NULL
            """)
            build_ms=(time.perf_counter()-started)*1000
            cur.execute("ANALYZE public.radacct")
            cur.execute("SELECT pg_relation_size('public.idx_perf_reconciliation_candidate')")
            size=cur.fetchone()[0]
            assert size>0
            print("PERF RECONCILIATION INDEX "+json.dumps({
                "bytes":size,"build_ms":round(build_ms,4)
            },sort_keys=True),flush=True)
            for label,user in cases:
                assert sample(cur,query,{"user":user},label,"duplicates-index")==results[label],label
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT reconciliation_index_trial")
            cur.execute("RELEASE SAVEPOINT reconciliation_index_trial")
        cur.execute("SELECT to_regclass('public.idx_perf_reconciliation_candidate') IS NULL")
        assert cur.fetchone()==(True,)
        for label,user in cases:
            assert sample(cur,query,{"user":user},label,"duplicates-after-rollback")==results[label],label
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT reconciliation_fixture")
        cur.execute("RELEASE SAVEPOINT reconciliation_fixture")
    cur.execute("SELECT count(*) FROM public.radacct")
    assert cur.fetchone()==(100000,),"Reconciliation fixture escaped rollback"
    for label,user in cases:
        cur.execute(query,{"user":user})
        assert cur.fetchall()==expected[label],label
    print("PERF RECONCILIATION PASS base_rows=100000 candidate_groups=120 "
          "sql_rows=101 exact_projection=true scope_controls=true index_rolled_back=true",flush=True)


def previous_reconciliation_query():
    # Frozen A02.03Z SQL from main 2720b51d; not derived from the current API.
    # Retained as an independent reference for the adopted shared grouping.
    return """
                SELECT g.nas_ip, g.session_id, g.started_at, g.row_count,
                       g.open_rows, g.anomalous_rows, g.raw_upload, g.raw_download,
                       g.identical_closed, evidence.items
                FROM public.app_lab_accounts l
                LEFT JOIN LATERAL (
                    SELECT a.nasipaddress::text AS nas_ip, a.acctsessionid AS session_id,
                           a.acctstarttime AS started_at, COUNT(*) AS row_count,
                           COUNT(*) FILTER (WHERE a.acctstoptime IS NULL) AS open_rows,
                           COUNT(*) FILTER (WHERE public.app_accounting_row_anomalous(a)) AS anomalous_rows,
                           SUM(GREATEST(COALESCE(a.acctinputoctets,0),0)::numeric) AS raw_upload,
                           SUM(GREATEST(COALESCE(a.acctoutputoctets,0),0)::numeric) AS raw_download,
                           (BOOL_AND(a.acctstoptime IS NOT NULL
                              AND a.acctupdatetime IS NOT NULL
                              AND a.acctsessiontime IS NOT NULL AND a.acctsessiontime >= 0
                              AND NOT public.app_accounting_row_anomalous(a))
                            AND COUNT(DISTINCT (a.acctupdatetime,a.acctstoptime,
                                a.acctsessiontime,a.acctinputoctets,a.acctoutputoctets)) = 1) AS identical_closed
                    FROM public.radacct a
                    WHERE a.username=l.username
                      AND a.nasipaddress IS NOT NULL AND a.acctsessionid IS NOT NULL
                      AND a.acctsessionid <> '' AND a.acctstarttime IS NOT NULL
                    GROUP BY a.nasipaddress,a.acctsessionid,a.acctstarttime
                    HAVING COUNT(*) > 1
                    ORDER BY a.acctstarttime DESC, a.nasipaddress::text COLLATE "C", a.acctsessionid COLLATE "C"
                    LIMIT 101
                ) g ON true
                CROSS JOIN LATERAL (
                    WITH closed_intervals AS (
                        SELECT a.nasipaddress,a.acctsessionid,a.acctstarttime,
                               MAX(a.acctstoptime) AS stopped_at
                        FROM public.radacct a
                        WHERE a.username=l.username
                          AND a.nasipaddress IS NOT NULL AND a.acctsessionid IS NOT NULL
                          AND a.acctsessionid <> '' AND a.acctstarttime IS NOT NULL
                          AND a.acctstoptime > a.acctstarttime
                        GROUP BY a.nasipaddress,a.acctsessionid,a.acctstarttime
                    ), ordered_intervals AS (
                        SELECT nasipaddress,acctsessionid,acctstarttime,
                               MAX(stopped_at) OVER (
                                   PARTITION BY nasipaddress,acctsessionid
                                   ORDER BY acctstarttime
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                               ) AS prior_end
                        FROM closed_intervals
                    ), witnesses AS (
                        SELECT DISTINCT ON (nasipaddress,acctsessionid)
                               nasipaddress,acctsessionid,acctstarttime,prior_end
                        FROM ordered_intervals
                        WHERE prior_end > acctstarttime
                        ORDER BY nasipaddress,acctsessionid,acctstarttime
                    ), bounded AS (
                        SELECT nasipaddress::text AS nas_ip,acctsessionid AS session_id,
                               acctstarttime AS later_start,prior_end
                        FROM witnesses
                        ORDER BY acctstarttime DESC,nasipaddress::text COLLATE "C",acctsessionid COLLATE "C"
                        LIMIT 101
                    )
                    SELECT COALESCE(jsonb_agg(jsonb_build_object(
                        'nasIp',nas_ip,'sessionId',session_id,
                        'laterStartedAt',later_start,'priorEndAt',prior_end)
                        ORDER BY later_start DESC,nas_ip COLLATE "C",session_id COLLATE "C"),'[]'::jsonb)::text AS items
                    FROM bounded
                ) evidence
                WHERE l.username=%(user)s
                ORDER BY g.started_at DESC, g.nas_ip COLLATE "C", g.session_id COLLATE "C"
    """


def reconciliation_extrema_candidate():
    # Candidate only: the original BOOL_AND validity condition guarantees
    # non-null values of all five fields for every valid closed snapshot.
    query=actual_reconciliation_query()
    pattern=r"COUNT\(DISTINCT \(a\.acctupdatetime,a\.acctstoptime,\s*a\.acctsessiontime,a\.acctinputoctets,a\.acctoutputoctets\)\)\s*=\s*1"
    fields=("acctupdatetime","acctstoptime","acctsessiontime","acctinputoctets","acctoutputoctets")
    equality=" AND ".join(f"MIN(a.{field}) = MAX(a.{field})" for field in fields)
    candidate,count=re.subn(pattern,"("+equality+")",query)
    assert count==1,"Extrema trial requires exactly one tuple-distinct aggregate"
    # Never remove BOOL_AND: extrema alone ignore NULL values.
    return candidate


def trial_reconciliation_extrema(cur,params,label,expected):
    actual=actual_reconciliation_query()
    candidate=reconciliation_extrema_candidate()
    reference=previous_reconciliation_query()
    cur.execute(reference,params)
    assert cur.fetchall()==expected,"Extrema reference mismatch"
    cur.execute("SELECT current_setting('work_mem')")
    original=cur.fetchone()[0]
    for budget in (original,"64kB","256kB","1MB"):
        cur.execute("SAVEPOINT extrema_budget")
        try:
            cur.execute("SELECT set_config('work_mem',%s,true)",(budget,))
            cur.fetchone()
            before=sample(cur,actual,params,label,"extrema-before-"+budget)
            after=sample(cur,candidate,params,label,"extrema-candidate-"+budget)
            repeat=sample(cur,actual,params,label,"extrema-repeat-"+budget)
            assert before==after==repeat==expected,"Extrema parity failed: "+label
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT extrema_budget")
            cur.execute("RELEASE SAVEPOINT extrema_budget")
        cur.execute("SELECT current_setting('work_mem')")
        assert cur.fetchone()==(original,),"Extrema work_mem escaped"
    print("PERF EXTREMA BUDGET PASS case="+label+" budgets=4 exact_projection=true restored=true",flush=True)


def verify_reconciliation_extrema_controls(cur):
    params={"user":"lab_000000000001"}
    cur.execute("SAVEPOINT extrema_controls")
    try:
        cur.execute("""
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,
                acctinputoctets,acctoutputoctets)
            SELECT 'extrema-control-'||g,md5('extrema-control-'||g||'-'||n),
                %(user)s,'192.0.2.254'::inet,
                '2020-01-01 00:00:00+00'::timestamptz,
                CASE WHEN g=7 OR (g=8 AND n=2) THEN NULL
                     ELSE '2020-01-01 00:00:40+00'::timestamptz+
                        CASE WHEN g=2 THEN n ELSE 0 END*interval '1 second' END,
                CASE WHEN g=9 THEN NULL
                     WHEN g=10 THEN '2019-12-31 23:59:59+00'::timestamptz
                     ELSE '2020-01-01 00:01:00+00'::timestamptz+
                        CASE WHEN g=3 THEN n ELSE 0 END*interval '1 second' END,
                CASE WHEN g=11 THEN NULL WHEN g=12 THEN -1
                     WHEN g=4 THEN 60+n ELSE 60 END,
                CASE WHEN g=13 OR (g=14 AND n=2) THEN NULL
                     WHEN g=15 THEN -1 WHEN g=5 THEN 10+n ELSE 10 END,
                CASE WHEN g=16 OR (g=17 AND n=2) THEN NULL
                     WHEN g=18 THEN -1 WHEN g=6 THEN 20+n ELSE 20 END
            FROM generate_series(1,18) g CROSS JOIN generate_series(1,2) n
        """,params)
        assert cur.rowcount==36
        cur.execute(actual_reconciliation_query(),params)
        expected=cur.fetchall()
        assert len(expected)==18
        for row in expected:
            g=int(row[1].rsplit("-",1)[1])
            assert row[3]==2 and row[4]==(2 if g==9 else 0)
            anomalies={10:2,13:2,14:1,15:2,16:2,17:1,18:2}
            assert row[5]==anomalies.get(g,0)
            upload={5:23,13:0,14:10,15:0}
            download={6:43,16:0,17:20,18:0}
            assert row[6:8]==(upload.get(g,20),download.get(g,40))
            assert row[8] is (g==1),"Extrema independent equality oracle"
            assert json.loads(row[9])==[]
        trial_reconciliation_extrema(cur,params,"extrema-invalid-and-mixed",expected)
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT extrema_controls")
        cur.execute("RELEASE SAVEPOINT extrema_controls")
    cur.execute("SELECT count(*) FROM public.radacct")
    assert cur.fetchone()==(100000,)
    cur.execute(actual_reconciliation_query(),params)
    assert cur.fetchall()==[(None,)*9+("[]",)]
    print("PERF EXTREMA CONTROLS PASS groups=18 nulls=true anomalies=true unequal_fields=true raw_totals=true rollback=true candidate_only=true",flush=True)


def compare_shared_reconciliation(cur):
    baseline=previous_reconciliation_query()
    candidate=actual_reconciliation_query()
    cases=(("shared-heavy","lab_000000000000"),("shared-typical","lab_000000000001"),
           ("shared-foreign","lab_0000000004e1"),("shared-missing","lab_ffffffffffff"))
    def paired(label,user,expected):
        params={"user":user}
        before=sample(cur,baseline,params,label,"shared-before")
        after=sample(cur,candidate,params,label,"shared-candidate")
        repeat=sample(cur,baseline,params,label,"shared-repeat")
        assert before==after==repeat==expected,"Shared reconciliation projection differs: "+label

    empty=[(None,)*9+("[]",)]
    for label,user in cases:
        expected=[] if label.endswith(("foreign","missing")) else empty
        paired(label,user,expected)
        if user==cases[0][1]:
            trial_reconciliation_extrema(cur,{"user":user},"extrema-heavy-clean",expected)
        else:
            cur.execute(reconciliation_extrema_candidate(),{"user":user})
            assert cur.fetchall()==expected

    # Both pages independently span 99, 100 and 101 identities. Each
    # fixture identity has two exact-start snapshots and a later interval.
    # This creates mixed lists, not just two independent empty controls.
    heavy=cases[0][1]
    params={"user":heavy}
    cur.execute("SAVEPOINT shared_reconciliation_trial")
    try:
        cur.execute("""
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,
                acctinputoctets,acctoutputoctets)
            SELECT 'shared-reconcile-'||g,md5('shared-reconcile-'||g||'-'||n),
                %(user)s,'192.0.2.250'::inet,
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+CASE WHEN n=3 THEN 1 ELSE 0 END)*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+60)*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+60)*interval '1 second',
                CASE WHEN n=3 THEN 59 ELSE 60 END,g,g*2
            FROM generate_series(1,101) g CROSS JOIN generate_series(1,3) n
        """,params)
        assert cur.rowcount==303
        for count in (101,100,99):
            label="shared-boundary-"+str(count)
            cur.execute("ANALYZE public.radacct")
            # Independent expectations for identities, ordering, timestamps,
            # raw counters and the exact/overlap counts in the live usage SQL.
            cur.execute(actual_usage_query(),params)
            assert cur.fetchone()[8:]==(count,count)
            expected=sample(cur,baseline,params,label,"shared-before")
            assert len(expected)==count
            items=json.loads(expected[0][9])
            assert len(items)==count
            epoch=datetime(2020,1,1,tzinfo=timezone.utc)
            for row,item,g in zip(expected,items,range(count,0,-1)):
                assert row[0] in ("192.0.2.250/32","192.0.2.250")
                assert row[1]=="shared-reconcile-"+str(g)
                assert row[2].replace(tzinfo=timezone.utc)==epoch+timedelta(seconds=g*100)
                assert row[3:9]==(2,0,0,2*g,4*g,True)
                assert json.loads(row[9])==items
                assert set(item)=={"nasIp","sessionId","laterStartedAt","priorEndAt"}
                assert item["nasIp"]==row[0] and item["sessionId"]==row[1]
                assert datetime.fromisoformat(item["laterStartedAt"]).replace(tzinfo=timezone.utc)==epoch+timedelta(seconds=g*100+1)
                assert datetime.fromisoformat(item["priorEndAt"]).replace(tzinfo=timezone.utc)==epoch+timedelta(seconds=g*100+60)
            assert sample(cur,candidate,params,label,"shared-candidate")==expected
            assert sample(cur,baseline,params,label,"shared-repeat")==expected
            if count==101:
                trial_reconciliation_extrema(cur,params,"extrema-boundary-101",expected)
                # Exercise sort/materialization spill at a deliberately low,
                # transaction-local memory budget; do not tune production.
                cur.execute("SELECT current_setting('work_mem')")
                original=cur.fetchone()[0]
                try:
                    cur.execute("SET LOCAL work_mem='64kB'")
                    assert sample(cur,baseline,params,label,"shared-lowmem-before")==expected
                    assert sample(cur,candidate,params,label,"shared-lowmem-actual")==expected
                    assert sample(cur,baseline,params,label,"shared-lowmem-repeat")==expected
                finally:
                    cur.execute("SELECT set_config('work_mem',%s,true)",(original,))
                    cur.fetchone()
                print("PERF SHARED RECONCILIATION LOWMEM PASS work_mem=64kB exact_projection=true restored=true",flush=True)
            if count>99:
                cur.execute("DELETE FROM public.radacct WHERE username=%(user)s AND acctsessionid=%(sid)s",
                            {"user":heavy,"sid":"shared-reconcile-"+str(count)})
                assert cur.rowcount==3
        for label,user in cases[1:]:
            paired(label+"-mixed",user,[] if label.endswith(("foreign","missing")) else empty)
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT shared_reconciliation_trial")
        cur.execute("RELEASE SAVEPOINT shared_reconciliation_trial")
    cur.execute("SELECT count(*) FROM public.radacct")
    assert cur.fetchone()==(100000,)
    paired("shared-heavy-restored",heavy,empty)
    print("PERF SHARED RECONCILIATION PASS boundaries=99,100,101 exact_projection=true scope_controls=true rollback=true actual_api_query=true",flush=True)


def trial_usage_guard_index(cur, guarded, cases, snapshot):
    # Candidate only: same real API query, same data, no planner forcing.
    # Roll back the partial index before any subsequent fixture or workload.
    cur.execute("SAVEPOINT usage_guard_index_trial")
    try:
        started=time.perf_counter()
        cur.execute("""
            CREATE INDEX idx_perf_usage_duplicate_candidate ON public.radacct
                (username,nasipaddress,acctsessionid,acctstarttime)
            WHERE nasipaddress IS NOT NULL
              AND acctsessionid IS NOT NULL AND acctsessionid <> ''
              AND acctstarttime IS NOT NULL
        """)
        build_ms=(time.perf_counter()-started)*1000
        cur.execute("ANALYZE public.radacct")
        cur.execute("SELECT pg_relation_size('public.idx_perf_usage_duplicate_candidate')")
        size=cur.fetchone()[0]
        assert size>0, "Candidate index has no storage"
        print("PERF USAGE INDEX "+json.dumps({
            "snapshot":snapshot,"bytes":size,"build_ms":round(build_ms,4)
        },sort_keys=True),flush=True)
        for label,user,expected in cases:
            result=sample(cur,guarded,{"user":user},label,"partial-index")
            assert result==expected, f"Candidate changed exact usage result: {label}"
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT usage_guard_index_trial")
        cur.execute("RELEASE SAVEPOINT usage_guard_index_trial")
    cur.execute("SELECT to_regclass('public.idx_perf_usage_duplicate_candidate') IS NULL")
    assert cur.fetchone()==(True,), "Candidate index survived rollback"
    # Re-measure the original path after index removal to expose warm-cache
    # and run-order effects instead of claiming a hardware-independent SLA.
    for label,user,expected in cases:
        result=sample(cur,guarded,{"user":user},label,"guard-after-rollback")
        assert result==expected, f"Rollback changed exact usage result: {label}"
    print(f"PERF USAGE INDEX TRIAL PASS snapshot={snapshot} cases={len(cases)} "
          "exact_projection=true index_rolled_back=true",flush=True)


def previous_usage_query():
    # Frozen A02.03F reference from main 6572a802; independent of the API.
    # Zero placeholder is valid only in these known non-overlap fixtures.
    return """
        SELECT s.upload_bytes, s.download_bytes, s.session_count,
               s.open_sessions, s.stale_sessions, s.anomalous_sessions,
               s.observed_nas_count, s.latest_accounting_at,
               d.duplicate_candidate_groups, 0::bigint AS overlap_candidate_identities
        FROM public.app_lab_accounts l
        LEFT JOIN LATERAL public.app_lab_usage_snapshot(l.username) s ON true
        CROSS JOIN LATERAL (
            SELECT count(*)::bigint AS duplicate_candidate_groups
            FROM (
                SELECT a.nasipaddress, a.acctsessionid, a.acctstarttime
                FROM public.radacct a
                WHERE a.username=l.username
                  AND a.nasipaddress IS NOT NULL
                  AND a.acctsessionid IS NOT NULL AND a.acctsessionid <> ''
                  AND a.acctstarttime IS NOT NULL
                GROUP BY a.nasipaddress, a.acctsessionid, a.acctstarttime
                HAVING count(*) > 1
            ) candidates
        ) d
        WHERE l.username=%(user)s
    """


def trial_usage_query_shape(cur, guarded, cases, snapshot):
    # Compare the frozen previous guard against the actual C# API SQL,
    # not a second handwritten copy of the optimized query.
    candidate = actual_usage_query()
    previous = previous_usage_query()
    assert guarded == candidate
    assert "WITH rows AS MATERIALIZED" in candidate
    for label,user,expected in cases:
        params={"user":user}
        before=sample(cur,previous,params,label,"shape-current")
        after=sample(cur,candidate,params,label,"shape-materialized")
        repeat=sample(cur,previous,params,label,"shape-current-repeat")
        assert before==after==repeat==expected, f"Query shape changed exact usage result: {label}"
    print(f"PERF USAGE SHAPE TRIAL PASS snapshot={snapshot} cases={len(cases)} "
          "exact_projection=true actual_api_query=true",flush=True)


def compare_usage_guard(cur):
    # Both reads run on the exact same snapshot with the migrated indexes.
    # The baseline is the pre-guard projection, with the same account boundary.
    legacy="""
        SELECT s.upload_bytes, s.download_bytes, s.session_count,
               s.open_sessions, s.stale_sessions, s.anomalous_sessions,
               s.observed_nas_count, s.latest_accounting_at
        FROM public.app_lab_accounts l
        LEFT JOIN LATERAL public.app_lab_usage_snapshot(l.username) s ON true
        WHERE l.username=%(user)s
    """
    guarded=actual_usage_query()
    cases=(("usage-guard-heavy","lab_000000000000"),
           ("usage-guard-typical","lab_000000000001"),
           ("usage-guard-foreign","lab_0000000004e1"),
           ("usage-guard-missing","lab_ffffffffffff"))
    clean_results=[]
    for label,user in cases:
        params={"user":user}
        before=sample(cur,legacy,params,label,"pre-guard")
        after=sample(cur,guarded,params,label,"with-guard")
        if label.endswith(("foreign","missing")):
            assert before==after==[],label
        else:
            assert len(before)==len(after)==1,label
            assert after[0][:8]==before[0] and after[0][8]==0,label
        clean_results.append((label,user,after))
    trial_usage_guard_index(cur,previous_usage_query(),clean_results,"clean")
    trial_usage_query_shape(cur,guarded,clean_results,"clean")

    # Add 100 known duplicate candidates for ONE heavy account, in the
    # existing disposable transaction. Source rows have unique session IDs.
    # The raw aggregate must retain all bytes; no heuristic deduplication.
    cur.execute("""
        WITH source AS (
            SELECT * FROM public.radacct
            WHERE username='lab_000000000000'
              AND acctstoptime IS NOT NULL AND acctstarttime IS NOT NULL
              AND acctinputoctets >= 0 AND acctoutputoctets >= 0
            ORDER BY radacctid LIMIT 100
        ), inserted AS (
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctinputoctets,acctoutputoctets)
            SELECT acctsessionid,md5('guard-duplicate-'||acctuniqueid),username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctinputoctets,acctoutputoctets
            FROM source RETURNING acctinputoctets,acctoutputoctets
        )
        SELECT count(*),sum(acctinputoctets),sum(acctoutputoctets) FROM inserted
    """)
    count,up,down=cur.fetchone()
    assert count==100,"Duplicate fixture row count"
    cur.execute("ANALYZE radacct")
    params={"user":"lab_000000000000"}
    cur.execute("SELECT count(*) FROM radacct")
    assert cur.fetchone()==(100100,),"Unexpected duplicate fixture population"
    before=sample(cur,legacy,params,"usage-guard-100-duplicates","pre-guard")
    after=sample(cur,guarded,params,"usage-guard-100-duplicates","with-guard")
    assert len(before)==len(after)==1
    assert after[0][:8]==before[0] and after[0][8]==100,"Duplicate candidate count or raw projection changed"
    cur.execute("""
        SELECT COALESCE(sum(GREATEST(COALESCE(acctinputoctets,0),0)::numeric),0),
               COALESCE(sum(GREATEST(COALESCE(acctoutputoctets,0),0)::numeric),0),
               count(*)
        FROM public.radacct WHERE username=%(user)s
    """,params)
    raw=cur.fetchone()
    assert after[0][:3]==raw,"Raw counters do not match stored rows"
    assert up>0 and down>0
    duplicate_results=[("usage-guard-100-duplicates",params["user"],after), *clean_results[1:]]
    trial_usage_guard_index(cur,previous_usage_query(),duplicate_results,"duplicates")
    trial_usage_query_shape(cur,guarded,duplicate_results,"duplicates")
    print("PERF USAGE GUARD PASS base_rows=100000 duplicate_rows=100 candidate_groups=100 controls=2 raw_totals_preserved=true",flush=True)

    # Additional isolated edge cases after the original 100100-row check.
    # A registered empty account must have a zero report, not disappear.
    cur.execute("""
        INSERT INTO app_lab_accounts(username,plan_id)
        VALUES ('lab_eeeeeeeeeeee','11111111-1111-4111-8111-111111111111'),
               ('lab_dddddddddddd','11111111-1111-4111-8111-111111111111');
        INSERT INTO radacct(acctsessionid,acctuniqueid,username,nasipaddress,
            acctstarttime,acctupdatetime,acctstoptime,acctinputoctets,acctoutputoctets)
        VALUES
          ('',md5('shape-empty-id-1'),'lab_dddddddddddd','10.255.70.21',now()-interval '2 minutes',now(),NULL,0,1),
          ('',md5('shape-empty-id-2'),'lab_dddddddddddd','10.255.70.21',now()-interval '2 minutes',now(),NULL,0,1),
          ('missing-start',md5('shape-null-start-1'),'lab_dddddddddddd','10.255.70.21',NULL,NULL,NULL,NULL,2),
          ('missing-start',md5('shape-null-start-2'),'lab_dddddddddddd','10.255.70.21',NULL,NULL,NULL,-1,2),
          ('duplicate',md5('shape-valid-1'),'lab_dddddddddddd','10.255.70.21',now()-interval '3 minutes',now(),now(),3,4),
          ('duplicate',md5('shape-valid-2'),'lab_dddddddddddd','10.255.70.21',now()-interval '3 minutes',now(),now(),3,4)
    """)
    edge_results=[]
    for label,user in (("usage-shape-empty","lab_eeeeeeeeeeee"),
                       ("usage-shape-invalid-identity","lab_dddddddddddd")):
        cur.execute(guarded,{"user":user})
        result=cur.fetchall()
        assert len(result)==1,label
        if label=="usage-shape-empty":
            assert result[0]==(0,0,0,0,0,0,0,None,0,0),label
        else:
            assert result[0][:7]==(6,14,6,4,0,2,1) and result[0][8:]==(1,0),label
        edge_results.append((label,user,result))
    trial_usage_query_shape(cur,guarded,edge_results,"edge-cases")


def verify_closed_overlap_projection(cur):
    # Independent positive and negative interval controls on real PostgreSQL.
    # The registered empty fixture is created by compare_usage_guard.
    params={"user":"lab_eeeeeeeeeeee"}
    query=actual_usage_query()
    cur.execute("SAVEPOINT closed_overlap_controls")
    try:
        cur.execute("""
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,
                acctinputoctets,acctoutputoctets)
            SELECT sid,md5('closed-overlap-control-'||n),%(user)s,nas::inet,
                '2020-01-01 00:00:00+00'::timestamptz+started*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+stopped*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+stopped*interval '1 second',
                stopped-started,1,2
            FROM (VALUES
                (1,'nested','192.0.2.251',0,100),
                (2,'nested','192.0.2.251',10,20),
                (3,'nested','192.0.2.251',30,40),
                (4,'touching','192.0.2.251',0,10),
                (5,'touching','192.0.2.251',10,20),
                (6,'different-nas','192.0.2.251',0,100),
                (7,'different-nas','192.0.2.252',1,100),
                (8,'touching','192.0.2.251',5,5)
            ) f(n,sid,nas,started,stopped)
        """,params)
        assert cur.rowcount==8
        result=sample(cur,query,params,"closed-overlap-controls","actual-api")
        assert len(result)==1
        assert result[0][:7]==(8,16,8,0,0,0,2)
        assert result[0][8:]==(0,1),"Expected one overlapping identity only"
        cur.execute(actual_reconciliation_query(),params)
        evidence=cur.fetchall()
        assert len(evidence)==1 and evidence[0][:9]==(None,)*9
        items=json.loads(evidence[0][9])
        assert len(items)==1 and items[0]["sessionId"]=="nested"
        assert items[0]["nasIp"] in ("192.0.2.251/32","192.0.2.251")
        assert datetime.fromisoformat(items[0]["laterStartedAt"]).replace(tzinfo=timezone.utc)==datetime(2020,1,1,0,0,10,tzinfo=timezone.utc)
        assert datetime.fromisoformat(items[0]["priorEndAt"]).replace(tzinfo=timezone.utc)==datetime(2020,1,1,0,1,40,tzinfo=timezone.utc)
        cur.execute("""
            DELETE FROM public.radacct
            WHERE username=%(user)s AND acctsessionid='nested'
        """,params)
        assert cur.rowcount==3
        cur.execute(query,params)
        result=cur.fetchall()
        assert len(result)==1 and result[0][:7]==(5,10,5,0,0,0,2)
        assert result[0][8:]==(0,0),"Nonoverlap controls must remain clear"
        cur.execute(actual_reconciliation_query(),params)
        assert cur.fetchall()==[(None,)*9+("[]",)]
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT closed_overlap_controls")
        cur.execute("RELEASE SAVEPOINT closed_overlap_controls")
    cur.execute(query,params)
    assert cur.fetchall()==[(0,0,0,0,0,0,0,None,0,0)]
    print("PERF CLOSED OVERLAP CONTROLS PASS nested=true touching=false different_nas=false zero_duration=false raw_totals_preserved=true",flush=True)


def indexes(plan):
    result=[]
    if "Index Name" in plan: result.append(plan["Index Name"])
    for child in plan.get("Plans",[]): result.extend(indexes(child))
    return result

def sample(cur,query,params,label,phase):
    cur.execute(query,params)
    rows=cur.fetchall()
    timings=[]
    blocks=[]
    temp_reads=[]
    temp_writes=[]
    sort_memory=[]
    used=set()
    # One warm-up and five measured executions. Timing and buffers refer to
    # PostgreSQL execution, not network/UI latency. No forced planner setting.
    for i in range(6):
        cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+query,params)
        report=cur.fetchone()[0][0]
        plan=report["Plan"]
        if i:
            timings.append(float(report["Execution Time"]))
            blocks.append(int(plan.get("Shared Hit Blocks",0))+int(plan.get("Shared Read Blocks",0)))
            temp_reads.append(int(plan.get("Temp Read Blocks",0)))
            temp_writes.append(int(plan.get("Temp Written Blocks",0)))
            def peak_sort_kb(node):
                own=int(node.get("Sort Space Used",0)) if node.get("Sort Space Type")=="Memory" else 0
                return max([own]+[peak_sort_kb(child) for child in node.get("Plans",[])])
            sort_memory.append(peak_sort_kb(plan))
            used.update(indexes(plan))
    metric={"phase":phase,"case":label,"rows":len(rows),
            "median_ms":round(statistics.median(timings),4),
            "max_ms":round(max(timings),4),
            "median_shared_blocks":statistics.median(blocks),
            "median_temp_read_blocks":statistics.median(temp_reads),
            "median_temp_written_blocks":statistics.median(temp_writes),
            "max_observed_sort_node_kb":max(sort_memory),"indexes":sorted(used)}
    print("PERF "+json.dumps(metric,sort_keys=True),flush=True)
    return rows

def connect(db):
    return psycopg2.connect(host="db",dbname=db,user="radius",
                            password=load_hex("DB_PASSWORD"),connect_timeout=5,
                            options="-c statement_timeout=30000 -c lock_timeout=5000")

def concurrent_workload(db, query, ids, phase):
    # Disjoint sessions avoid an artificial conflict between writers.
    # Each transaction commits one cumulative accounting snapshot. Readers
    # use the real API query and must never see an unregistered account.
    barrier=threading.Barrier(6,timeout=20)
    def worker(number):
        conn=connect(db)
        timings=[]
        try:
            with conn.cursor() as cur:
                barrier.wait()
                if number<4:
                    for ident in ids[number*250:(number+1)*250]:
                        start=time.perf_counter()
                        cur.execute("""
                            UPDATE radacct SET acctinputoctets=radacctid*100+1,
                                acctoutputoctets=radacctid*100+2,
                                acctupdatetime=acctstarttime+interval '2 minutes'
                            WHERE radacctid=%s AND acctstoptime IS NULL
                            """,(ident,))
                        assert cur.rowcount==1,"Unexpected accounting update count"
                        conn.commit()
                        timings.append((time.perf_counter()-start)*1000)
                else:
                    for _ in range(100):
                        start=time.perf_counter()
                        cur.execute(query,{"user":"","state":"open", "stale_before":datetime.now(timezone.utc)-timedelta(minutes=10)})
                        rows=cur.fetchall()
                        assert len(rows)==101,"Session result limit changed"
                        assert all(int(row[0][4:],16)<1000 for row in rows),"Foreign session escaped"
                        conn.commit()
                        timings.append((time.perf_counter()-start)*1000)
            return timings
        finally:
            conn.close()
    started=time.perf_counter()
    with ThreadPoolExecutor(max_workers=6) as executor:
        jobs=[executor.submit(worker,n) for n in range(6)]
        samples=[job.result() for job in jobs]
    duration=time.perf_counter()-started
    for kind, values in (("write",sum(samples[:4],[])),("read",sum(samples[4:],[]))):
        values.sort()
        assert len(values)==(1000 if kind=="write" else 200)
        print("PERF CONCURRENT "+json.dumps({
            "phase":phase,"kind":kind,"operations":len(values),
            "median_ms":round(statistics.median(values),4),
            "p95_ms":round(values[math.ceil(len(values)*.95)-1],4),
            "max_ms":round(values[-1],4),
            "workload_seconds":round(duration,4)
        },sort_keys=True),flush=True)

def compare_concurrent_writes(conn,db,query):
    # Previous read comparison rolled back. Recreate the fixture and commit
    # only in the disposable database so six independent connections see it.
    with conn.cursor() as cur:
        remove_migrated_indexes_for_baseline(cur)
        seed(cur)
        cur.execute("""
            CREATE TEMP TABLE perf_original AS
            SELECT radacctid,acctinputoctets,acctoutputoctets,acctupdatetime
            FROM radacct WHERE username='lab_000000000000'
              AND acctstoptime IS NULL AND acctstarttime IS NOT NULL
            ORDER BY radacctid LIMIT 1000
            """)
        cur.execute("SELECT radacctid FROM perf_original ORDER BY radacctid")
        ids=[row[0] for row in cur.fetchall()]
        assert len(ids)==1000
    conn.commit()

    def verify():
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*),count(*) FILTER (
                    WHERE a.acctinputoctets=a.radacctid*100+1
                    AND a.acctoutputoctets=a.radacctid*100+2
                    AND a.acctupdatetime=a.acctstarttime+interval '2 minutes'
                    AND a.acctstoptime IS NULL)
                FROM radacct a JOIN perf_original o USING(radacctid)
                """)
            assert cur.fetchone()==(1000,1000),"Concurrent cumulative updates differ"
            cur.execute("SELECT count(*) FROM radacct")
            assert cur.fetchone()==(100000,),"Session count changed"
            cur.execute("SELECT * FROM app_lab_usage_snapshot('lab_000000000000')")
            report=cur.fetchone()
        conn.commit()
        return report

    concurrent_workload(db,query,ids,"baseline")
    baseline=verify()
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE radacct a SET acctinputoctets=o.acctinputoctets,
                acctoutputoctets=o.acctoutputoctets,acctupdatetime=o.acctupdatetime
            FROM perf_original o WHERE a.radacctid=o.radacctid
            """)
        assert cur.rowcount==1000
        for statement in CANDIDATES: cur.execute(statement)
        cur.execute("ANALYZE radacct")
    conn.commit()
    concurrent_workload(db,query,ids,"candidate")
    candidate=verify()
    # Stale counts can legitimately move with the clock; compare cumulative
    # values, session/open counts, anomalies, NAS count and last accounting.
    assert baseline[:4]==candidate[:4] and baseline[5:]==candidate[5:], "Usage report changed"
    print("PERF CONCURRENT exact cumulative updates and lab isolation preserved",flush=True)
    compare_concurrent_usage(conn,db,ids)


def compare_concurrent_usage(conn,db,ids):
    # Same committed disposable fixture and identical indexes in both runs.
    # No production writes. Each writer increments disjoint sessions once;
    # both SQL shapes are compared inside one read-only MVCC snapshot.
    current=actual_usage_query()
    previous=previous_usage_query()
    heavy={"user":"lab_000000000000"}
    with conn.cursor() as cur:
        cur.execute(previous,heavy)
        initial=cur.fetchone()
        cur.execute(current,heavy)
        assert cur.fetchone()==initial and initial[8]==0
        cur.execute("SELECT count(*) FROM radacct")
        assert cur.fetchone()==(100000,)
    conn.commit()

    def run_phase(primary,reference,phase):
        barrier=threading.Barrier(6,timeout=60)
        def worker(number):
            worker_conn=connect(db)
            timings=[]
            try:
                if number>=4:
                    worker_conn.set_session(isolation_level="REPEATABLE READ",readonly=True)
                with worker_conn.cursor() as cur:
                    for batch in range(10):
                        barrier.wait()
                        if number<4:
                            start_index=number*250+batch*25
                            for ident in ids[start_index:start_index+25]:
                                started=time.perf_counter()
                                cur.execute("""
                                    UPDATE public.radacct
                                    SET acctinputoctets=acctinputoctets+1,
                                        acctoutputoctets=acctoutputoctets+2
                                    WHERE radacctid=%s AND acctstoptime IS NULL
                                    """,(ident,))
                                assert cur.rowcount==1,"Usage workload write count"
                                worker_conn.commit()
                                timings.append((time.perf_counter()-started)*1000)
                        else:
                            for _ in range(10):
                                started=time.perf_counter()
                                cur.execute(primary,heavy)
                                result=cur.fetchall()
                                timings.append((time.perf_counter()-started)*1000)
                                cur.execute(reference,heavy)
                                assert result==cur.fetchall() and len(result)==1,"Concurrent usage snapshot mismatch"
                                row=result[0]
                                delta=row[0]-initial[0]
                                assert 0<=delta<=1000 and row[1]-initial[1]==2*delta,"Concurrent usage counters inconsistent"
                                assert row[2:4]==initial[2:4] and row[5:]==initial[5:],"Concurrent usage identity changed"
                                worker_conn.commit()
                            for username in ("lab_0000000004e1","lab_ffffffffffff"):
                                params={"user":username}
                                cur.execute(primary,params)
                                assert cur.fetchall()==[],"Concurrent usage scope escaped"
                                cur.execute(reference,params)
                                assert cur.fetchall()==[],"Reference usage scope escaped"
                                worker_conn.commit()
                        barrier.wait()
                return timings
            except BaseException:
                barrier.abort()
                raise
            finally:
                worker_conn.close()

        started=time.perf_counter()
        with ThreadPoolExecutor(max_workers=6) as executor:
            jobs=[executor.submit(worker,n) for n in range(6)]
            samples=[job.result() for job in jobs]
        duration=time.perf_counter()-started
        for kind,values in (("write",sum(samples[:4],[])),("usage-read",sum(samples[4:],[]))):
            values.sort()
            assert len(values)==(1000 if kind=="write" else 200)
            print("PERF USAGE CONCURRENT "+json.dumps({
                "phase":phase,"kind":kind,"operations":len(values),
                "median_ms":round(statistics.median(values),4),
                "p95_ms":round(values[math.ceil(len(values)*.95)-1],4),
                "max_ms":round(values[-1],4),
                "workload_seconds":round(duration,4),
                "read_timing":"primary_sql_only_paired_reference_untimed"
            },sort_keys=True),flush=True)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*),count(*) FILTER (
                    WHERE acctinputoctets=radacctid*100+2
                      AND acctoutputoctets=radacctid*100+4)
                FROM public.radacct WHERE radacctid=ANY(%s)
                """,(ids,))
            assert cur.fetchone()==(1000,1000),"Usage workload lost or repeated writes"
            cur.execute("SELECT count(*) FROM public.radacct")
            assert cur.fetchone()==(100000,),"Usage workload row count changed"
            cur.execute(current,heavy)
            final=cur.fetchone()
            cur.execute(previous,heavy)
            assert final==cur.fetchone(),"Final usage projection differs"
            assert final[:2]==(initial[0]+1000,initial[1]+2000),"Final usage totals differ"
            assert final[2:4]==initial[2:4] and final[5:]==initial[5:],"Final usage identity differs"
        conn.commit()
        print(f"PERF USAGE CONCURRENT PASS phase={phase} writes=1000 paired_reads=200 "
              "scope_controls=40 exact_projection=true",flush=True)

    run_phase(previous,current,"previous")
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE public.radacct SET acctinputoctets=acctinputoctets-1,
                acctoutputoctets=acctoutputoctets-2 WHERE radacctid=ANY(%s)
            """,(ids,))
        assert cur.rowcount==1000
        cur.execute(current,heavy)
        restored=cur.fetchone()
        assert restored[:4]==initial[:4] and restored[5:]==initial[5:],"Usage workload reset mismatch"
        cur.execute("ANALYZE public.radacct")
    conn.commit()
    run_phase(current,previous,"materialized")
    print("PERF USAGE CONCURRENT exact writes and paired MVCC reads preserved",flush=True)

def compare_concurrent_reconciliation(conn,db):
    # Existing disposable DB already has 100k rows and both session indexes.
    # Use independent synthetic closed sessions; never mutate a real account.
    previous=previous_reconciliation_query()
    current=actual_reconciliation_query()
    extrema=reconciliation_extrema_candidate()
    heavy={"user":"lab_000000000000"}
    other={"user":"lab_000000000001"}
    prefix="reconcile-concurrent-"
    nas="192.0.2.253"
    rounds=5
    empty=[(None,)*9+("[]",)]
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.radacct")
        assert cur.fetchone()==(100000,)
        for params in (heavy,other):
            cur.execute(current,params)
            assert cur.fetchall()==empty
        cur.execute("""
            INSERT INTO public.radacct(acctsessionid,acctuniqueid,username,nasipaddress,
                acctstarttime,acctupdatetime,acctstoptime,acctsessiontime,
                acctinputoctets,acctoutputoctets)
            SELECT 'reconcile-concurrent-'||g,
                md5(u.username||'-reconcile-concurrent-'||g||'-'||n),
                u.username,'192.0.2.253'::inet,
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+CASE WHEN n=3 THEN 1 ELSE 0 END)*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+60)*interval '1 second',
                '2020-01-01 00:00:00+00'::timestamptz+(g*100+60)*interval '1 second',
                CASE WHEN n=3 THEN 59 ELSE 60 END,
                CASE WHEN u.username=%(user)s THEN g ELSE g+1000 END,
                CASE WHEN u.username=%(user)s THEN g*2 ELSE (g+1000)*2 END
            FROM (VALUES (%(user)s,100),(%(other)s,1)) u(username,upper_g)
            CROSS JOIN LATERAL generate_series(1,u.upper_g) g
            CROSS JOIN generate_series(1,3) n
        """,{"user":heavy["user"],"other":other["user"]})
        assert cur.rowcount==303
        cur.execute("ANALYZE public.radacct")
        cur.execute(current,heavy)
        initial=cur.fetchall()
        cur.execute(previous,heavy)
        assert cur.fetchall()==initial and len(initial)==100
        witnesses=json.loads(initial[0][9])
        assert len(witnesses)==100
        cur.execute(current,other)
        other_initial=cur.fetchall()
        cur.execute(previous,other)
        assert cur.fetchall()==other_initial and len(other_initial)==1
        assert other_initial[0][1]==prefix+"1"
        assert other_initial[0][3:9]==(2,0,0,2002,4004,True)
        assert len(json.loads(other_initial[0][9]))==1
    conn.commit()

    def verify_snapshot(rows):
        assert len(rows)==100,"Concurrent reconciliation page size"
        for row,original,item,g in zip(rows,initial,witnesses,range(100,0,-1)):
            assert row[0] in (nas,nas+"/32") and row[1]==prefix+str(g)
            assert row[:6]==original[:6] and row[8] is True
            assert row[3:6]==(2,0,0)
            assert item["sessionId"]==row[1] and item["nasIp"]==row[0]
            assert row[9]==original[9],"Concurrent overlap witness changed"
            delta=row[6]-2*g
            assert 0<=delta<=2*rounds and delta%2==0
            assert row[7]==4*g+2*delta,"Concurrent paired counters differ"

    def verify_final(increments):
        with conn.cursor() as cur:
            cur.execute(current,heavy)
            rows=cur.fetchall()
            cur.execute(previous,heavy)
            assert rows==cur.fetchall()
            verify_snapshot(rows)
            assert all(row[6:8]==(2*(g+increments),4*(g+increments))
                       for row,g in zip(rows,range(100,0,-1)))
            cur.execute("""
                SELECT count(*),count(*) FILTER (
                    WHERE acctinputoctets=split_part(acctsessionid,'-',3)::int
                        + CASE WHEN acctsessiontime=60 THEN %(increments)s ELSE 0 END
                      AND acctoutputoctets=2*acctinputoctets)
                FROM public.radacct WHERE username=%(user)s
                  AND nasipaddress='192.0.2.253'::inet
                  AND acctsessionid IN (SELECT 'reconcile-concurrent-'||g FROM generate_series(1,100) g)
            """,{"user":heavy["user"],"increments":increments})
            assert cur.fetchone()==(300,300),"Lost/repeated reconciliation writes"
            cur.execute(current,other)
            assert cur.fetchall()==other_initial,"Other registered account changed"
            cur.execute("SELECT count(*) FROM public.radacct")
            assert cur.fetchone()==(100303,)
        conn.commit()

    def run_phase(primary,reference,phase,budget=None):
        barrier=threading.Barrier(6,timeout=60)
        def worker(number):
            connection=None
            timings=[]
            try:
                connection=connect(db)
                if number>=4:
                    connection.set_session(isolation_level="REPEATABLE READ",readonly=True)
                with connection.cursor() as cur:
                    if number>=4:
                        cur.execute("SHOW work_mem")
                        default_budget=cur.fetchone()[0]
                        connection.commit()

                    def apply_read_budget():
                        if budget is not None:
                            cur.execute("SELECT set_config('work_mem',%s,true)",(budget,))
                            assert cur.fetchone()==(budget,), "Concurrent reconciliation work_mem not applied"

                    for _ in range(rounds):
                        barrier.wait()
                        if number<4:
                            for g in range(number*25+1,(number+1)*25+1):
                                started=time.perf_counter()
                                cur.execute("""
                                    UPDATE public.radacct
                                    SET acctinputoctets=acctinputoctets+1,
                                        acctoutputoctets=acctoutputoctets+2
                                    WHERE username=%(user)s AND acctsessionid=%(sid)s
                                      AND nasipaddress='192.0.2.253'::inet AND acctsessiontime=60
                                """,{"user":heavy["user"],"sid":prefix+str(g)})
                                assert cur.rowcount==2
                                connection.commit()
                                timings.append((time.perf_counter()-started)*1000)
                        else:
                            for _ in range(10):
                                apply_read_budget()
                                started=time.perf_counter()
                                cur.execute(primary,heavy)
                                rows=cur.fetchall()
                                timings.append((time.perf_counter()-started)*1000)
                                cur.execute(reference,heavy)
                                assert rows==cur.fetchall(),"Concurrent reconciliation snapshot mismatch"
                                verify_snapshot(rows)
                                connection.commit()
                            for params,expected in ((other,other_initial),
                                    ({"user":"lab_0000000004e1"},[]),
                                    ({"user":"lab_ffffffffffff"},[])):
                                apply_read_budget()
                                cur.execute(primary,params)
                                assert cur.fetchall()==expected,"Concurrent reconciliation scope escaped"
                                cur.execute(reference,params)
                                assert cur.fetchall()==expected
                                connection.commit()
                        barrier.wait()
                    if number>=4:
                        cur.execute("SHOW work_mem")
                        assert cur.fetchone()==(default_budget,), "Concurrent reconciliation work_mem escaped"
                        connection.commit()
                return timings
            except BaseException:
                barrier.abort()
                raise
            finally:
                if connection is not None:
                    connection.close()
        started=time.perf_counter()
        with ThreadPoolExecutor(max_workers=6) as executor:
            jobs=[executor.submit(worker,n) for n in range(6)]
            samples=[job.result() for job in jobs]
        duration=time.perf_counter()-started
        for kind,values in (("write",sum(samples[:4],[])),("reconciliation-read",sum(samples[4:],[]))):
            values.sort()
            assert len(values)==(500 if kind=="write" else 100)
            print("PERF RECONCILIATION CONCURRENT "+json.dumps({
                "phase":phase,"kind":kind,"operations":len(values),
                "reader_work_mem":budget or "default",
                "median_ms":round(statistics.median(values),4),
                "p95_ms":round(values[math.ceil(len(values)*.95)-1],4),
                "max_ms":round(values[-1],4),
                "workload_seconds":round(duration,4),
                "read_timing":"primary_sql_and_fetch_paired_reference_untimed"
            },sort_keys=True),flush=True)
        verify_final(rounds)
        print(f"PERF RECONCILIATION CONCURRENT PASS phase={phase} write_transactions=500 updated_rows=1000 paired_reads=100 scope_controls=30 exact_projection=true",flush=True)

    def reset_fixture():
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE public.radacct
                SET acctinputoctets=acctinputoctets-%(rounds)s,
                    acctoutputoctets=acctoutputoctets-2*%(rounds)s
                WHERE username=%(user)s AND nasipaddress='192.0.2.253'::inet
                  AND acctsessionid IN (SELECT 'reconcile-concurrent-'||g FROM generate_series(1,100) g)
                  AND acctsessiontime=60
            """,{"user":heavy["user"],"rounds":rounds})
            assert cur.rowcount==200
            cur.execute("ANALYZE public.radacct")
        conn.commit()
        verify_final(0)

    try:
        verify_final(0)
        run_phase(previous,current,"previous")
        reset_fixture()
        run_phase(current,previous,"shared")
        reset_fixture()
        run_phase(current,extrema,"shared-64kB","64kB")
        reset_fixture()
        run_phase(extrema,current,"extrema-64kB","64kB")
        print("PERF EXTREMA CONCURRENT PASS exact_projection=true "
              "work_mem=64kB candidate_only=true",flush=True)
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("""
                DELETE FROM public.radacct WHERE nasipaddress='192.0.2.253'::inet
                  AND ((username=%(user)s AND acctsessionid IN
                        (SELECT 'reconcile-concurrent-'||g FROM generate_series(1,100) g))
                    OR (username=%(other)s AND acctsessionid='reconcile-concurrent-1'))
            """,{"user":heavy["user"],"other":other["user"]})
            assert cur.rowcount==303
            cur.execute("SELECT count(*) FROM public.radacct")
            assert cur.fetchone()==(100000,)
            for params in (heavy,other):
                cur.execute(current,params)
                assert cur.fetchall()==empty
        conn.commit()
    print("PERF RECONCILIATION CONCURRENT CLEANUP PASS base_rows=100000 fixture_rows_removed=303 phases=4",flush=True)


def main():
    if os.environ.get("CI")!="true" or os.environ.get("RADIUS_PERF_TEST_ACK")!="isolated-ci":
        raise RuntimeError("Isolated CI acknowledgement required")
    db=os.environ["MIGRATION_DB_NAME"]
    if not re.fullmatch(r"radius_mig_[a-f0-9]{8}",db):
        raise RuntimeError("Unsafe performance database")
    conn=psycopg2.connect(host="db",dbname=db,user="radius",
                          password=load_hex("DB_PASSWORD"),connect_timeout=5)
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='60s'")
            cur.execute("SELECT count(*) FROM radacct")
            assert cur.fetchone()==(0,)
            remove_migrated_indexes_for_baseline(cur)
            seed(cur)
            query=actual_session_query()
            # Freeze the cutoff across baseline and candidate measurements.
            cutoff=datetime.now(timezone.utc)-timedelta(minutes=10)
            cases=[(state,{"user":"","state":state,"stale_before":cutoff},query) for state in ("all","open","closed","stale")]
            cases += [("single-heavy",{"user":"lab_000000000000","state":"all","stale_before":cutoff},query),
                      ("foreign-denied",{"user":"lab_0000000004e1","state":"all","stale_before":cutoff},query),
                      ("usage-heavy",{"user":"lab_000000000000"},"SELECT * FROM app_lab_usage_snapshot(%(user)s)")]
            before={label:sample(cur,q,p,label,"baseline") for label,p,q in cases}
            for label in ("all","open","closed","stale","single-heavy"):
                assert len(before[label])==101,label
                assert all(int(row[0][4:],16)<1000 for row in before[label]),label
            assert before["foreign-denied"]==[]
            assert len(before["usage-heavy"])==1 and before["usage-heavy"][0][2]>5000
            for statement in CANDIDATES: cur.execute(statement)
            cur.execute("ANALYZE radacct")
            for label,p,q in cases:
                after=sample(cur,q,p,label,"candidate")
                assert after==before[label],f"Changed result or order: {label}"
            cur.execute("""SELECT relname,pg_relation_size(oid) FROM pg_class
                WHERE relname IN ('idx_perf_session_recent','idx_perf_session_user_recent') ORDER BY relname""")
            for name,size in cur.fetchall():
                print(f"PERF INDEX {name} bytes={size}",flush=True)
            compare_reconciliation(cur)
            compare_shared_reconciliation(cur)
            verify_reconciliation_extrema_controls(cur)
            compare_usage_guard(cur)
            verify_closed_overlap_projection(cur)
        # Everything, including candidate indexes and data, is rolled back.
        conn.rollback()
        print("PERF exact query results and lab isolation preserved; no production index applied")
        compare_concurrent_writes(conn,db,query)
        compare_concurrent_reconciliation(conn,db)
    finally:
        conn.close()

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("Accounting performance fixture failed ("+type(exc).__name__+")",file=sys.stderr)
        # Only assertions contain fixed test-case labels, never row data or passwords.
        if isinstance(exc,AssertionError): print(str(exc),file=sys.stderr)
        if isinstance(exc,psycopg2.Error): print("SQLSTATE "+str(exc.pgcode),file=sys.stderr)
        sys.exit(1)
