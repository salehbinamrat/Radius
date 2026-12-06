from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]

class ReconciliationEvidenceChecks(unittest.TestCase):
    def test_read_only_bounded_and_scoped(self):
        s = (ROOT / "src/RadiusManager.Api/LabReconciliationEndpoints.cs").read_text()
        self.assertEqual(s.count("ExecuteReaderAsync(ct)"), 1)
        for marker in ("LEFT JOIN LATERAL", "a.username=l.username", "l.username=@name",
                       "GROUP BY a.nasipaddress,a.acctsessionid,a.acctstarttime",
                       "WITH grouped AS MATERIALIZED", "WHERE row_count > 1", "LIMIT 101", "PageLimit = 100",
                       "identical-closed-snapshots", "mixed-or-incomplete-snapshots",
                       "overlapIdentities", "overlapHasMore", "WHERE prior_end > acctstarttime",
                       "reconciliationApplied = false", "billingVerified = false",
                       "quotaEnforced = false"):
            self.assertIn(marker, s)
        for keyword in ("MapPost", "MapPut", "MapDelete", "ExecuteNonQuery", "DELETE FROM", "UPDATE public", "INSERT INTO"):
            self.assertNotIn(keyword, s)
        self.assertIn("api.MapLabReconciliationEndpoints()",
                      (ROOT / "src/RadiusManager.Api/LabUsageEndpoints.cs").read_text())
        script = ROOT / "scripts/accounting-smoke.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)
        for marker in ("check_no_candidates", "verify_evidence mixed-or-incomplete-snapshots 2 300 600",
                       "verify_evidence mixed-or-incomplete-snapshots 1 400 800",
                       "verify_evidence identical-closed-snapshots 0 600 1200",
                       "ACCOUNTING_RECONCILIATION_EVIDENCE_PASS",
                       "verify_reconciliation_boundary 100", "verify_reconciliation_boundary 99",
                       "ACCOUNTING_RECONCILIATION_BOUNDARY_PASS",
                       "reconciliation-isolation-fixture.py", "other_username", "ACCOUNTING_OVERLAP_EVIDENCE_PASS"):
            self.assertIn(marker, script.read_text())

    def test_transaction_fixture_is_wired(self):
        helper = (ROOT / "scripts/reconciliation-isolation-fixture.py").read_text()
        compile(helper, "reconciliation-isolation-fixture.py", "exec")
        for marker in ("BEGIN;", "ROLLBACK;", "COMMIT;", "FIXTURE_READY",
                       "ACCOUNTING_RECONCILIATION_ISOLATION_PASS",
                       "ACCOUNTING_RECONCILIATION_MVCC_PASS"):
            self.assertIn(marker, helper)
