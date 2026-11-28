"""Exercise the shared PAP probe with disposable command fixtures, no real secrets."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/lab-radius-pap.sh"


class LabPapChecks(unittest.TestCase):
    def test_probe_redacts_credentials_and_requires_actual_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fakebin = root / "bin"
            fakebin.mkdir()
            fixture_tmp = root / "temps"
            fixture_tmp.mkdir()
            secret = "a" * 48
            password = "b" * 24
            reader = root / "reader.sh"
            reader.write_text('#!/bin/bash\nprintf "%s\\n" "$FIXTURE_SECRET"\n')
            # Run the actual container command locally; only the absolute
            # secret-reader path is redirected to a disposable fixture.
            docker = fakebin / "docker"
            docker.write_text("""#!/bin/bash
set -euo pipefail
[[ "$1 $2 $3 $4 $5 $6" == 'compose exec -T radius bash -c' ]]
[[ "$*" != *"$FIXTURE_SECRET"* && "$*" != *"$FIXTURE_PASSWORD"* ]]
command=${7//\\/opt\\/radius\\/radius_secret_input.sh/$FIXTURE_READER}
exec bash -c "$command" "${@:8}"
""")
            client = fakebin / "radclient"
            client.write_text("""#!/bin/bash
set -euo pipefail
[[ "$*" != *"$FIXTURE_SECRET"* && "$*" != *"$FIXTURE_PASSWORD"* ]]
[[ "$1 $2 $3 $4 $5 $6" == '-x -r 1 -t 3 -S' ]]
[[ "$(stat -c %a "$7")" == 600 ]]
[[ "$(cat "$7")" == "$FIXTURE_SECRET" ]]
[[ "$8 $9" == '127.0.0.1:1812 auth' ]]
payload=$(cat)
[[ "$payload" == *"User-Name = \\"lab_0123456789ab\\""* ]]
[[ "$payload" == *"User-Password = \\"$FIXTURE_PASSWORD\\""* ]]
[[ "$payload" == *'Message-Authenticator = 0x00'* ]]
touch "$FIXTURE_MARKER"
printf 'User-Password = "%s"\\nShared secret: %s\\n' "$FIXTURE_PASSWORD" "$FIXTURE_SECRET"
case "$FIXTURE_MODE" in
  accept) printf 'Received Access-Accept Id 1\\n\\tMikrotik-Rate-Limit = "256k/1024k"\\n' ;;
  reject) printf 'Received Access-Reject Id 1\\n'; exit 1 ;;
  diagnostic) printf 'Expected Access-Accept got Access-Reject\\n'; exit 1 ;;
  wrongrate) printf 'Received Access-Accept Id 1\\n\\tMikrotik-Rate-Limit = "256k/10240k"\\n' ;;
  duplicate) printf 'Received Access-Accept Id 1\\nReceived Access-Reject Id 1\\n' ;;
  timeout) exit 124 ;;
esac
""")
            for cmd in (docker, client):
                cmd.chmod(0o700)
            marker = root / "invoked"
            for mode, expected, rate, ok in (
                    ("accept", "Access-Accept", "256k/1024k", True),
                    ("reject", "Access-Reject", "", True),
                    ("diagnostic", "Access-Reject", "", False),
                    ("wrongrate", "Access-Accept", "256k/1024k", False),
                    ("duplicate", "Access-Accept", "", False),
                    ("timeout", "Access-Reject", "", False),
                    ("reject", "Access-Accept", "", False)):
                with self.subTest(mode=mode, expected=expected):
                    marker.unlink(missing_ok=True)
                    env = {**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
                           "TMPDIR": str(fixture_tmp), "FIXTURE_SECRET": secret,
                           "FIXTURE_PASSWORD": password, "FIXTURE_READER": str(reader),
                           "FIXTURE_MARKER": str(marker), "FIXTURE_MODE": mode}
                    result = subprocess.run(
                        ["bash", "-c", 'set -euo pipefail; source "$1"; lab_radius_pap "$2" "$3" "$4" "$5"',
                         "bash", str(HELPER), "lab_0123456789ab", password, expected, rate],
                        env=env, capture_output=True, timeout=10)
                    self.assertTrue(marker.is_file(), "fake protocol client must have run")
                    self.assertEqual(result.returncode == 0, ok)
                    self.assertEqual(result.stdout + result.stderr, b"")
                    self.assertEqual(list(fixture_tmp.iterdir()), [])

    def test_both_real_smokes_use_shared_probe(self):
        for name in ("smoke-test.sh", "lab-account-smoke.sh"):
            source = (ROOT / "scripts" / name).read_text()
            self.assertIn("source scripts/lab-radius-pap.sh", source)
            self.assertIn("Access-Accept", source)
            self.assertIn("Access-Reject", source)
            self.assertNotIn("radtest", source)
            self.assertLess(source.index("set +x"), source.index("source .env"))
        smoke = (ROOT / "scripts/smoke-test.sh").read_text()
        self.assertNotIn("tee ", smoke)
        self.assertNotIn("-v password=", smoke)
        self.assertIn("AND value='%s'", smoke)
        self.assertIn("Laboratory credential cleanup failed", smoke)
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("run: bash scripts/smoke-test.sh", ci)
        self.assertIn("run: bash scripts/lab-account-smoke.sh", ci)
