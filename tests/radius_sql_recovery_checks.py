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
        self.assertEqual(source.count("lab_radius_accounting_observe"), 1)
        observation = source.split("outage_observe() {", 1)[1].split("outage_snapshot() {", 1)[0]
        self.assertIn("(( stopped == 1 )) && db_is_stopped", observation)
        self.assertIn("LAB_ACCOUNTING_ORDER_ACK=isolated-ci lab_radius_accounting_observe", observation)
        self.assertIn("db_is_stopped || return 1", observation)
        self.assertIn('wire_packet "$@" | lab_radius_accounting', source)
        self.assertIn("run: bash scripts/incident-recovery-smoke.sh",
                      (ROOT / ".github/workflows/ci.yml").read_text())


    def test_outage_replay_requires_exact_state_and_authenticated_replies(self):
        source = SCRIPT.read_text()
        for marker in ("OUTAGE_ACCOUNTING_OBSERVED", "OUTAGE_ACCOUNTING_UNSAFE_ACK",
                       "NO_REPLY/NO_REPLY/NO_REPLY", "check_outage_snapshot",
                       "OUTAGE_ACCOUNTING_NO_FALSE_ACK_PASS", "for replay in 1 2",
                       "'3|3|500|1000'", "OUTAGE_ACCOUNTING_REPLAY_PASS",
                       "nas_replay_simulated=true", "server_buffering_verified=false",
                       "billing_ready=false", "false|exited"):
            self.assertIn(marker, source)
        markers = ("db_before=$(docker compose ps -q db)", "docker compose stop db",
                   "outage_start=$(outage_observe", "outage_stop=$(outage_observe",
                   'wait_archive closed "$incident"', "OUTAGE_ACCOUNTING_NO_FALSE_ACK_PASS",
                   "for replay in 1 2", "OUTAGE_ACCOUNTING_REPLAY_PASS",
                   "RADIUS_SQL_AUTOMATIC_RECOVERY_PASS", "docker compose restart radius")
        positions = [source.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

    def test_first_replay_concurrent_starts_require_both_replies_before_snapshot(self):
        source = SCRIPT.read_text()
        section = source.split("OUTAGE_ACCOUNTING_NO_FALSE_ACK_PASS", 1)[1].split(
            "for replay in 1 2", 1)[0]
        markers = ('wire "$session_prefix-outage-start" Start 70 0 0 0 &',
                   'wait "$start_pid"', 'OUTAGE_ACCOUNTING_CONCURRENT_START_NO_REPLY',
                   'outage-start|70|70|NULL|0|0|0', 'OUTAGE_ACCOUNTING_CONCURRENT_START_PASS')
        positions = [section.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(section.count(markers[0]), 2)
        self.assertIn('for start_pid in "$first_start" "$second_start"', section)

    def test_concurrent_stop_and_stale_interim_settle_to_exact_closed_row(self):
        source = SCRIPT.read_text()
        section = source.split("OUTAGE_ACCOUNTING_CONCURRENT_START_PASS", 1)[1].split(
            "for replay in 1 2", 1)[0]
        markers = ('wire "$session_prefix-outage-stop" Stop 90 80 300 600 &',
                   'wire "$session_prefix-outage-stop" Interim-Update 20 10 4 8 &',
                   'wait "$settle_pid"', 'OUTAGE_ACCOUNTING_CONCURRENT_SETTLE_NO_REPLY',
                   'check_outage_snapshot', 'outage-stop|10|90|90|80|300|600',
                   'OUTAGE_ACCOUNTING_CONCURRENT_SETTLE_PASS')
        for marker in markers:
            self.assertIn(marker, section)
        positions = [section.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('for settle_pid in "$stop_replay" "$stale_interim"', section)
        self.assertIn('outage-interim|10|40|NULL|30|10|20', section)
        self.assertIn('outage-start|70|70|NULL|0|0|0', section)


    def test_outage_wire_fixture_only_includes_valid_optional_class(self):
        source = SCRIPT.read_text()
        function = "wire_packet() {" + source.split("wire_packet() {", 1)[1].split("\nwire() {", 1)[0]
        driver = "set -eu\nrecovery_user=lab_0123456789ab\nbase=1000\n" + function + '\nwire_packet "$@"'
        args = ["sid", "Stop", "540", "180", "300", "600"]
        def packet(*optional):
            return subprocess.run(["bash", "-c", driver, "fixture", *args, *optional],
                                  capture_output=True, text=True, check=False)
        plain = packet()
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("NAS-Port = 9\nAcct-Status-Type = Stop\nEvent-Timestamp = 1540\n", plain.stdout)
        self.assertNotIn("Class = ", plain.stdout)
        token = "0x61693a" + "a1" * 16
        classified = packet(token)
        self.assertEqual(classified.returncode, 0, classified.stderr)
        self.assertEqual(classified.stdout.replace(f"Class = {token}\n", ""), plain.stdout)
        self.assertIn(f"Class = {token}\n", classified.stdout)
        invalid = packet("not-a-lab-class")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(invalid.stdout, "")

    def test_class_loss_characterization_across_recovery_stays_separate(self):
        source = SCRIPT.read_text()
        markers = (
            'wire "$session_prefix-outage-class" Start 360 0 0 0 "$outage_class_token"',
            'check_class_outage_snapshot "$class_open"',
            'docker compose stop db',
            'class_stop=$(outage_observe "$session_prefix-outage-class" Stop 540 180 300 600)',
            'wait_archive closed "$incident"',
            '[[ "$class_stop" == NO_REPLY ]]',
            'wire "$session_prefix-outage-class" Stop 540 180 300 600',
            "check_class_outage_snapshot \"$class_open\"$'\\n'\"$class_closed\"",
            'wire "$session_prefix-outage-class" Stop 540 180 300 600 "$outage_class_token"',
            "check_class_outage_snapshot \"$class_closed\"$'\\n'\"$class_closed\"",
            "outage_class_totals", "'2|2|600|1200'", "OUTAGE_CLASS_LOSS_CHARACTERIZED",
            "RADIUS_SQL_AUTOMATIC_RECOVERY_PASS", "docker compose restart radius",
        )
        positions = [source.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        section = source.split("OUTAGE_ACCOUNTING_REPLAY_PASS", 1)[1].split("# Four independent workers", 1)[0]
        self.assertIn('check_class_outage_snapshot ""', section)
        self.assertIn('[[ "$(identity)" == "$radius_before" ]]', section)
        self.assertIn("double_count_risk=true billing_ready=false", section)
        self.assertIn("AND acctsessionid=:'prefix'||'-outage-class'", section)


if __name__ == "__main__":
    unittest.main()
