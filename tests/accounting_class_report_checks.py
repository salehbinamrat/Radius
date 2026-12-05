"""Guard the real Class-loss report acceptance, without claiming a mock proves wire behavior."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/accounting-smoke.sh"


class AccountingClassReportChecks(unittest.TestCase):
    def test_isolation_and_mandatory_ci(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
        source = SCRIPT.read_text()
        for marker in ('CI requires wire acceptance', 'LAB_CLASS_REPORT_ACK:-',
                       'validate_lab_compose.py', 'lab_radius_accounting',
                       'if (( wire_class )); then'):
            self.assertIn(marker, source)
        self.assertNotIn('lab_radius_accounting_observe', source)
        self.assertLess(source.index('validate_lab_compose.py'), source.index('plan_json='))
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn('LAB_CLASS_REPORT_ACK: isolated-ci', ci)
        self.assertIn('run: bash scripts/accounting-smoke.sh --wire-class-loss', ci)

    def test_report_checks_independent_cycles_and_missing_class(self):
        source = SCRIPT.read_text()
        markers = ('verify_class_report 3 0 0 1050 3070 1',
                   'verify_class_report 4 1 0 1150 3270 0',
                   'verify_class_report 5 2 1 1350 3670 0',
                   'verify_class_report 5 1 1 1450 3870 0',
                   'verify_class_report 5 0 1 1650 4270 0',
                   "'3|3|1|2'", 'DELETE FROM radacct WHERE username=:', 
                   'ACCOUNTING_CLASS_WIRE_REPORT_PASS')
        section = source.split('if (( wire_class )); then', 1)[1]
        positions = [section.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(section.count('verify_class_report 5 0 1 1650 4270 0'), 2)
        for marker in ('"duplicateCandidateGroups":groups', '"billingVerified":False',
                       '"quotaEnforced":False', '"reportIsFinal":bool(final)',
                       'count(DISTINCT acctuniqueid)', 'verify 0 1000 3000 0 1'):
            self.assertIn(marker, section)

    def test_start_drift_characterizes_exact_grouping_blind_spot(self):
        source = SCRIPT.read_text().split("# Preserve the characterized exact-start blind spot", 1)[1]
        for marker in ('wire_report "$drift_class" Start 0 0 0 0',
                       'wire_report "$drift_class" Interim-Update 30 30 100 200',
                       'wire_report "" Stop 90 89 300 600',
                       'verify_class_report 4 1 0 1400 3800 0',
                       'wire_report "$drift_class" Stop 90 90 300 600',
                       'verify_class_report 4 0 0 1600 4200 0 1',
                       "extract(epoch from acctstarttime)::bigint=:'base'::bigint+1",
                       "'2|2|1|1'", "DELETE FROM radacct WHERE username=:",
                       "verify 0 1000 3000 0 1",
                       "ACCOUNTING_CLASS_START_DRIFT_GUARDED"):
            self.assertIn(marker, source)
        self.assertEqual(source.count('verify_class_report 4 0 0 1600 4200 0 1'), 2)
        self.assertGreaterEqual(source.count("check_no_candidates"), 2)
        self.assertIn("ACCOUNTING_OVERLAP_EVIDENCE_PASS", source)
        self.assertIn('len(r["overlapIdentities"])==1', source)
        self.assertLess(source.index("DELETE FROM radacct WHERE username=:"),
                        source.index("ACCOUNTING_CLASS_START_DRIFT_GUARDED"))
