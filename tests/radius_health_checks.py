from pathlib import Path
import unittest
import subprocess

ROOT = Path(__file__).resolve().parents[1]

class RadiusHealthChecks(unittest.TestCase):
    def test_probe_is_fixed_loopback_read_only_and_secret_is_not_in_argv(self):
        source = (ROOT / "radius/health-probe.sh").read_text()
        for item in ('127.0.0.1:1812 status', 'Message-Authenticator = 0x00',
                     '-S "$secret_file"', 'umask 077', 'mktemp', 'trap ', 'timeout 4s',
                     'Received Access-Accept'):
            self.assertIn(item, source)
        self.assertNotIn('User-Name', source)
        self.assertNotIn('User-Password', source)
        self.assertNotIn('set -x', source)
        self.assertNotIn('18121', source)

    def test_status_response_classifier_is_strict_and_redacted(self):
        script = ROOT / "radius/health-probe.sh"
        valid = "Received Access-Accept Id 7 from 127.0.0.1:1812"
        secret = "synthetic-private-diagnostic"
        cases = (
            (0, valid, "", ""),
            (0, valid, secret, ""),
            (0, "", valid, "RESPONSE_HEADER_MISSING"),
            (0, valid+"\\n"+valid, "", "RESPONSE_HEADER_MULTIPLE"),
            (0, "Received Access-Reject Id 7", "", "RESPONSE_TYPE_INVALID"),
            (0, "Received Accounting-Response Id 7", "", "RESPONSE_TYPE_INVALID"),
            (0, valid, "verification failed "+secret, "RESPONSE_VERIFICATION_FAILED"),
            (0, valid, "Received bad packet "+secret, "RESPONSE_VERIFICATION_FAILED"),
            (124, "", secret, "CLIENT_TIMEOUT"),
            (137, valid, secret, "CLIENT_TIMEOUT"),
            (1, "", "No reply from server for ID 7 socket 3", "NO_REPLY"),
            (1, valid, secret, "CLIENT_FAILED"),
            (1, "", secret, "CLIENT_FAILED"),
        )
        for rc, reply, diagnostics, reason in cases:
            with self.subTest(rc=rc, reason=reason):
                result = subprocess.run(
                    ["bash", "-c", 'source "$1"; verify_status_reply "$2" "$3" "$4"',
                     "status-test", str(script), str(rc), reply, diagnostics],
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1 if reason else 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "RADIUS_STATUS_PROBE_FAILED reason="+reason+"\\n" if reason else "")
                self.assertNotIn(secret, result.stdout+result.stderr)

    def test_healthcheck_is_bounded_and_not_a_new_network_listener(self):
        compose = (ROOT / "compose.yaml").read_text()
        self.assertIn('test: ["CMD", "/usr/local/bin/radius-health-publish.sh"]', compose)
        self.assertIn('timeout: 5s', compose)
        self.assertNotIn('18121', compose)
        docker = (ROOT / "radius/Dockerfile").read_text()
        self.assertIn('COPY health-probe.sh /usr/local/bin/radius-health-probe.sh', docker)

    def test_real_ci_probe_checks_positive_and_negative_without_mutating_accounts(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        smoke = (ROOT / "scripts/radius-health-smoke.sh").read_text()
        self.assertIn('LAB_RADIUS_STATUS_ACK: isolated-ci', ci)
        self.assertIn('run: bash scripts/radius-health-smoke.sh', ci)
        self.assertIn('LAB_RADIUS_STATUS_ACK', smoke)
        self.assertIn('docker inspect', smoke)
        self.assertIn('RADIUS probe accepted an incorrect secret', smoke)
        self.assertNotIn('radcheck', smoke)
        self.assertNotIn('docker compose stop', smoke)

if __name__ == '__main__':
    unittest.main()
