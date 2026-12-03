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
        self.assertLess(source.index("            compare_usage_guard(cur)"),
                        source.index("        conn.rollback()"))

    def test_usage_shape_trial_keeps_account_scope_and_exact_parity(self):
        source=(ROOT/"tests/accounting_query_performance.py").read_text()
        for marker in ("WITH rows AS MATERIALIZED", "previous_usage_query()",
                       "candidate = actual_usage_query()", "shape-current-repeat",
                       "assert before==after==repeat==expected",
                       'trial_usage_query_shape(cur,guarded,clean_results,"clean")',
                       'trial_usage_query_shape(cur,guarded,duplicate_results,"duplicates")',
                       "usage-shape-empty", "usage-shape-invalid-identity",
                       "result[0]==(0,0,0,0,0,0,0,None,0)",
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

if __name__=="__main__":
    unittest.main()
