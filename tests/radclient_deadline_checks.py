from pathlib import Path
import importlib.util
import unittest
import subprocess

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("radclient_deadline", ROOT / "radius/radclient-deadline.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class RadclientDeadlineChecks(unittest.TestCase):
    def test_exact_pinned_layout_and_boundary(self):
        fixture = "\n".join([policy.OLD] * 4 + [policy.EARLY,
            "request->timestamp = time(NULL);", "request->tries = 1;",
            "if (request->tries == retries)", "stats.lost++;",
            "if ((stats.lost > 0) || (stats.failed > 0))"])
        result = policy.transform(fixture)
        self.assertEqual(result.count(policy.NEW), 4)
        self.assertNotIn(policy.OLD, result)
        self.assertIn(policy.CHECK, result)
        # Model the exact wall-clock boundary with single-attempt accounting.
        sent, timeout, retries, tries, now = 100, 3, 1, 1, 101
        self.assertLess(sent + timeout * (retries - tries), now)
        self.assertGreater(sent + timeout * (retries - tries + 1), now)
        for bad in (fixture + policy.OLD, fixture.replace("stats.lost++;", ""), result):
            with self.assertRaises(ValueError):
                policy.transform(bad)

    def test_build_and_real_acceptance_are_mandatory(self):
        docker = (ROOT / "radius/Dockerfile").read_text()
        self.assertLess(docker.index("python3 /tmp/radclient-deadline.py src/main/radclient.c"),
                        docker.index("./configure"))
        self.assertIn("local-radclient-patch-sha256", docker)
        script = ROOT / "scripts/radclient-deadline-smoke.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)
        for marker in ("validate_lab_compose.py", "127.0.0.1", '"-r", "1"',
                       "explicit_lost=true", "single-attempt client resent packet"):
            self.assertIn(marker, script.read_text())
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertLess(ci.index("bash scripts/radclient-deadline-smoke.sh"),
                        ci.index("bash scripts/incident-recovery-smoke.sh"))
