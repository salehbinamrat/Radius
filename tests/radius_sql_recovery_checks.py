"""Static safety/order contracts; actual SQL recovery requires the CI wire test."""
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/incident-recovery-smoke.sh"


class RadiusSqlRecoveryChecks(unittest.TestCase):
    def test_script_syntax_and_isolation(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
        source = SCRIPT.read_text()
        for marker in ('"${GITHUB_ACTIONS:-}" == true', '"${LAB_INCIDENT_FAILURE_ACK:-}" == isolated-ci',
                       "validate_lab_compose.py", "Recovery identity already in use",
                       "owned_fixture=1", "DELETE FROM radacct WHERE username=:'username'",
                       "DELETE FROM radcheck WHERE username=:'username'",
                       "DELETE FROM radpostauth WHERE username=:'username'"):
            self.assertIn(marker, source)
        self.assertLess(source.index("validate_lab_compose.py"), source.index("INSERT INTO radcheck"))

    def test_strict_recovery_precedes_any_radius_restart(self):
        source = SCRIPT.read_text()
        markers = ("radius_before=$(identity)", "RADIUS_SQL_PRE_OUTAGE_PASS",
                   "docker compose stop db", 'wait_archive closed "$incident"',
                   "RADIUS_SQL_AUTOMATIC_RECOVERY_PASS", "docker compose restart radius")
        positions = [source.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        for marker in ("{{.Id}}|{{.State.StartedAt}}|{{.RestartCount}}",
                       '[[ "$(identity)" == "$radius_before" ]]',
                       'wire "$session_prefix-prior" Interim-Update 120 120 200 400',
                       'wire "$session_prefix-prior" Stop 180 180 300 600',
                       'for worker in 1 2 3 4', 'for j in 1 2', 'wait "$pid"',
                       "count(DISTINCT acctuniqueid)", "generate_series(1,4)",
                       "'9|9|1|8|1900|3800'", "all_pool_sockets_proven=false",
                       "lab_radius_accounting", "RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL"):
            self.assertIn(marker, source)
        self.assertNotIn("lab_radius_accounting_observe", source)
        self.assertIn("run: bash scripts/incident-recovery-smoke.sh",
                      (ROOT / ".github/workflows/ci.yml").read_text())


if __name__ == "__main__":
    unittest.main()
