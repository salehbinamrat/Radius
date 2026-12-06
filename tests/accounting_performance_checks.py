from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]

class AccountingPerformanceChecks(unittest.TestCase):
    def test_fixture_is_isolated_and_uses_real_schema(self):
        shell=(ROOT/"scripts/accounting-query-performance.sh").read_text()
        for marker in ("isolated-ci","createdb","dropdb","radius_mig_","trap cleanup EXIT",
                       "postgresql/schema.sql","/opt/radius/migrate.py","LabSessionEndpoints.cs"):
            self.assertIn(marker,shell)
        self.assertNotIn("DROP TABLE",shell)
        workflow=(ROOT/".github/workflows/ci.yml").read_text()
        self.assertIn("bash scripts/accounting-query-performance.sh",workflow)

    def test_comparison_keeps_correctness_and_reports_real_metrics(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("generate_series(1,100000)","EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)",
                       "statistics.median","foreign-denied","actual_session_query()",
                       "assert after==before[label]","conn.rollback()","pg_relation_size"):
            self.assertIn(marker,source)
        self.assertNotIn("enable_seqscan",source)

    def test_usage_guard_benchmark_uses_live_query_and_preserves_raw_data(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        shell=(ROOT/"scripts/accounting-query-performance.sh").read_text()
        self.assertIn("LabUsageEndpoints.cs:/opt/radius/LabUsageEndpoints.cs:ro",shell)
        for marker in ("actual_usage_query()", "compare_usage_guard(cur)",
                       "usage-guard-heavy", "usage-guard-typical",
                       "usage-guard-foreign", "usage-guard-missing",
                       "assert before==after==[]", "after[0][8]==0",
                       "after[0][8]==100", "after[0][:8]==before[0]",
                       "after[0][:3]==raw", "100100",
                       "PERF USAGE GUARD PASS"):
            self.assertIn(marker,source)
        # Check the entry point, not a rollback in an unrelated helper.
        main=source.split("\ndef main():",1)[1].split('\nif __name__=="__main__":',1)[0]
        self.assertLess(main.index("            compare_usage_guard(cur)"),
                        main.index("        conn.rollback()"))
        self.assertLess(main.index("        conn.rollback()"),
                        main.index("        compare_concurrent_writes(conn,db,query)"))
        self.assertLess(main.index("        compare_concurrent_writes(conn,db,query)"),
                        main.index("        compare_concurrent_reconciliation(conn,db)"))

    def test_usage_shape_trial_keeps_account_scope_and_exact_parity(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("WITH rows AS MATERIALIZED", "previous_usage_query()",
                       "candidate = actual_usage_query()", "shape-current-repeat",
                       "assert before==after==repeat==expected",
                       'trial_usage_query_shape(cur,guarded,clean_results,"clean")',
                       'trial_usage_query_shape(cur,guarded,duplicate_results,"duplicates")',
                       "usage-shape-empty", "usage-shape-invalid-identity",
                       "result[0]==(0,0,0,0,0,0,0,None,0,0)",
                       "result[0][:7]==(6,14,6,4,0,2,1)",
                       "actual_api_query=true"):
            self.assertIn(marker,source)

    def test_live_usage_query_is_account_scoped_and_materialized(self):
        api=(ROOT/"src/RadiusManager.Api/LabUsageEndpoints.cs").read_text()
        for marker in ("WITH rows AS MATERIALIZED", "WHERE a.username=l.username",
                       "public.app_accounting_row_anomalous(a)", "FROM totals CROSS JOIN duplicates",
                       "GROUP BY nasipaddress,acctsessionid,acctstarttime",
                       "WHERE l.username=@name", "BillingVerified = false", "QuotaEnforced = false"):
            self.assertIn(marker,api)

    def test_concurrent_write_benchmark_preserves_correctness(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("ThreadPoolExecutor(max_workers=6)","threading.Barrier(6",
                       "ids[number*250:(number+1)*250]","range(100)",
                       "conn.commit()","p95_ms","PERF CONCURRENT",
                       "assert cur.fetchone()==(1000,1000)",
                       "assert baseline[:4]==candidate[:4]",
                       "Foreign session escaped","lock_timeout=5000",
                       "compare_concurrent_writes(conn,db,query)"):
            self.assertIn(marker,source)
        self.assertLess(source.index('concurrent_workload(db,query,ids,"baseline")'),
                        source.index('concurrent_workload(db,query,ids,"candidate")'))

    def test_concurrent_usage_benchmark_preserves_snapshot_and_scope(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("compare_concurrent_usage(conn,db,ids)",
                       'isolation_level="REPEATABLE READ",readonly=True',
                       "for batch in range(10)", "start_index=number*250+batch*25",
                       "result==cur.fetchall() and len(result)==1",
                       "row[1]-initial[1]==2*delta",
                       "Concurrent usage scope escaped",
                       "Usage workload lost or repeated writes",
                       "initial[0]+1000,initial[1]+2000",
                       "Usage workload reset mismatch",
                       'run_phase(previous,current,"previous")',
                       'run_phase(current,previous,"materialized")',
                       "writes=1000 paired_reads=200", "scope_controls=40 exact_projection=true",
                       "primary_sql_only_paired_reference_untimed"):
            self.assertIn(marker,source)

    def test_reconciliation_benchmark_uses_live_query_and_rollback(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        shell=(ROOT/"scripts/accounting-query-performance.sh").read_text()
        self.assertIn("LabReconciliationEndpoints.cs:/opt/radius/LabReconciliationEndpoints.cs:ro",shell)
        for marker in ("actual_reconciliation_query()", "compare_reconciliation(cur)",
                       "reconciliation-heavy", "reconciliation-typical",
                       "reconciliation-foreign", "reconciliation-missing",
                       "generate_series(1,120)", "assert len(result)==101",
                       "row[3:9]==(2,0,0,2*g,4*g,True)",
                       "ROLLBACK TO SAVEPOINT reconciliation_index_trial",
                       "ROLLBACK TO SAVEPOINT reconciliation_fixture",
                       "PERF RECONCILIATION PASS"):
            self.assertIn(marker,source)
        self.assertLess(source.index("            compare_reconciliation(cur)"),
                        source.index("            compare_usage_guard(cur)"))

    def test_closed_overlap_sql_alias_and_real_controls(self):
        api=(ROOT/"src/RadiusManager.Api/LabUsageEndpoints.cs").read_text()
        for marker in ("overlap_summary AS (",
                       "CROSS JOIN overlap_summary",
                       "overlap_summary.overlap_candidate_identities",
                       "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING",
                       "WHERE prior_end > acctstarttime"):
            self.assertIn(marker,api)
        self.assertNotRegex(api,r"\boverlaps\b")
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("verify_closed_overlap_projection(cur)",
                       "SAVEPOINT closed_overlap_controls",
                       "result[0][8:]==(0,1)",
                       "result[0][8:]==(0,0)",
                       "PERF CLOSED OVERLAP CONTROLS PASS"):
            self.assertIn(marker,source)

    def test_shared_reconciliation_uses_live_query_and_independent_reference(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        trial=source.split("def previous_reconciliation_query():",1)[1].split("def trial_usage_guard_index(",1)[0]
        for marker in ("baseline=previous_reconciliation_query()", "candidate=actual_reconciliation_query()",
                       "before==after==repeat==expected",
                       "for count in (101,100,99)", "cur.fetchone()[8:]==(count,count)",
                       "ROLLBACK TO SAVEPOINT shared_reconciliation_trial",
                       "PERF SHARED RECONCILIATION PASS", "actual_api_query=true",
                       "SET LOCAL work_mem='64kB'", "PERF SHARED RECONCILIATION LOWMEM PASS",
                       "set_config('work_mem',%s,true)"):
            self.assertIn(marker,trial)
        self.assertEqual(trial.split("def compare_shared_reconciliation",1)[0].count("FROM public.radacct a"),2)
        self.assertIn("            compare_shared_reconciliation(cur)",source)
        api=(ROOT/"src/RadiusManager.Api/LabReconciliationEndpoints.cs").read_text()
        self.assertIn("WITH grouped AS MATERIALIZED",api)
        self.assertEqual(api.count("FROM public.radacct a"),1)
        for marker in ("median_temp_read_blocks", "median_temp_written_blocks", "max_observed_sort_node_kb"):
            self.assertIn(marker,source)

    def test_concurrent_reconciliation_uses_real_query_and_mixed_evidence(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        section=source.split("def compare_concurrent_reconciliation(conn,db):",1)[1].split("def main():",1)[0]
        for marker in ("previous=previous_reconciliation_query()", "current=actual_reconciliation_query()",
                       "cur.rowcount==303", "verify_snapshot(rows)", "row[9]==original[9]",
                       'isolation_level="REPEATABLE READ",readonly=True',
                       "ThreadPoolExecutor(max_workers=6)", "rounds=5",
                       "rows==cur.fetchall()", "cur.rowcount==2", "cur.fetchone()==(300,300)",
                       'run_phase(previous,current,"previous")', 'run_phase(current,previous,"shared")',
                       "verify_final(0)", "other_initial", "scope_controls=30",
                       "write_transactions=500 updated_rows=1000 paired_reads=100",
                       "PERF RECONCILIATION CONCURRENT CLEANUP PASS", "fixture_rows_removed=303"):
            self.assertIn(marker,section)
        self.assertIn("        compare_concurrent_reconciliation(conn,db)",source)

    def test_extrema_trial_preserves_validity_and_does_not_change_runtime(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        trial=source.split("def reconciliation_extrema_candidate():",1)[1].split("def compare_shared_reconciliation(cur):",1)[0]
        for marker in ("query=actual_reconciliation_query()", "re.subn", "count==1",
                       "MIN(a.{field}) = MAX(a.{field})", "BOOL_AND",
                       'for budget in (original,"64kB","256kB","1MB")',
                       "before==after==repeat==expected",
                       "ROLLBACK TO SAVEPOINT extrema_budget",
                       "cur.fetchone()==(original,)", "cur.rowcount==36",
                       "row[8] is (g==1)", "PERF EXTREMA CONTROLS PASS",
                       "ROLLBACK TO SAVEPOINT extrema_controls"):
            self.assertIn(marker,trial)
        self.assertIn("            verify_reconciliation_extrema_controls(cur)",source)
        self.assertIn('trial_reconciliation_extrema(cur,params,"extrema-boundary-101",expected)',source)
        api=(ROOT/"src/RadiusManager.Api/LabReconciliationEndpoints.cs").read_text()
        self.assertIn("COUNT(DISTINCT (a.acctupdatetime,a.acctstoptime,",api)
        self.assertNotIn("MIN(a.acctupdatetime)",api)

    def test_concurrent_extrema_uses_bounded_read_only_trials(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        section=source.split("def compare_concurrent_reconciliation(conn,db):",1)[1].split("def main():",1)[0]
        for marker in ('extrema=reconciliation_extrema_candidate()',
                       'run_phase(current,extrema,"shared-64kB","64kB")',
                       'run_phase(extrema,current,"extrema-64kB","64kB")',
                       "set_config('work_mem',%s,true)",
                       'cur.fetchone()==(default_budget,)',
                       'PERF EXTREMA CONCURRENT PASS',
                       "fixture_rows_removed=303 phases=4"):
            self.assertIn(marker,section)
        self.assertEqual(section.count("apply_read_budget()"),3)
        self.assertEqual(section.count("reset_fixture()"),4)

if __name__=="__main__":
    unittest.main()
