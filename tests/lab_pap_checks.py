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
if [[ "$FIXTURE_MODE" == acct-docker-failure ]]; then
  printf 'Docker output: %s\\n' "$FIXTURE_SECRET"
  printf 'Docker stderr: %s\\n' "$FIXTURE_PASSWORD" >&2
  exit 99
fi
# Both the producer and client must receive complete regular-file input.
[[ -f /proc/self/fd/0 ]]
case "$FIXTURE_MODE" in
  acct-input-dropped) exec bash -c "$command" "${@:8}" </dev/null ;;
  acct-input-truncated) head -c 10 | bash -c "$command" "${@:8}"; exit $? ;;
esac
exec bash -c "$command" "${@:8}"
""")
            client = fakebin / "radclient"
            client.write_text("""#!/bin/bash
set -euo pipefail
[[ "$*" != *"$FIXTURE_SECRET"* && "$*" != *"$FIXTURE_PASSWORD"* ]]
[[ "$1 $2 $3 $4 $5 $6" == '-x -r 1 -t 3 -S' ]]
[[ "$(stat -c %a "$7")" == 600 ]]
[[ "$(cat "$7")" == "$FIXTURE_SECRET" ]]
[[ -f /proc/self/fd/0 ]]
payload=$(cat)
if [[ "$FIXTURE_MODE" == acct-* ]]; then
  [[ "$8 ${9} ${10}" == '-s 127.0.0.1:1813 acct' ]]
  summary() {
    printf 'Packet summary:\\n Accepted : 1\\n Rejected : 0\\n Lost : 0\\n Passed filter : 1\\n Failed filter : 0\\n'
  }
  [[ "$payload" == *'Acct-Status-Type = Interim-Update'* ]]
  [[ "$payload" == *'Acct-Input-Gigawords = 1'* ]]
  [[ "$payload" == *'Acct-Output-Octets = 7'* ]]
  touch "$FIXTURE_MARKER"
  printf 'Shared secret: %s\\n' "$FIXTURE_SECRET"
  case "$FIXTURE_MODE" in
    acct-ok) printf 'Received Accounting-Response Id 1\\n'; summary ;;
    acct-stderr-header) printf 'Received Accounting-Response Id 1\\n' >&2; summary ;;
    acct-missing-summary) printf 'Received Accounting-Response Id 1\\n' ;;
    acct-lost-summary) printf 'Received Accounting-Response Id 1\\n Accepted : 1\\n Rejected : 0\\n Lost : 1\\n Passed filter : 1\\n Failed filter : 0\\n' ;;
    acct-diagnostic) printf 'Expected Accounting-Response\\n' ;;
    acct-no-request) printf 'Packet summary:\\n Accepted : 0\\n Rejected : 0\\n Lost : 0\\n Passed filter : 0\\n Failed filter : 0\\n' ;;
    acct-duplicate) printf 'Received Accounting-Response Id 1\\nReceived Accounting-Response Id 2\\n' ;;
    acct-wrong) printf 'Received Access-Accept Id 1\\n' ;;
    acct-failure) printf 'Received Accounting-Response Id 1\\n'; exit 1 ;;
    acct-timeout) exit 124 ;;
    acct-no-reply) printf 'No reply from server for ID 1 socket 3\\n'; exit 1 ;;
    acct-bad-verify) printf 'Reply verification failed\\nNo reply from server for ID 1 socket 3\\n'; exit 1 ;;
    acct-mixed) printf 'Received Accounting-Response Id 1\\nReceived Access-Reject Id 1\\n' ;;
    *) exit 99 ;;
  esac
  exit 0
fi
[[ "$8 $9" == '127.0.0.1:1812 auth' ]]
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
                    ("reject", "Access-Accept", "", False),
                    ("acct-ok", "Accounting-Response", "", True),
                    ("acct-diagnostic", "Accounting-Response", "", False),
                    ("acct-no-request", "Accounting-Response", "", False),
                    ("acct-input-dropped", "Accounting-Response", "", False),
                    ("acct-input-truncated", "Accounting-Response", "", False),
                    ("acct-input-empty", "Accounting-Response", "", False),
                    ("acct-input-dropped", "observe", "", False),
                    ("acct-duplicate", "Accounting-Response", "", False),
                    ("acct-wrong", "Accounting-Response", "", False),
                    ("acct-failure", "Accounting-Response", "", False),
                    ("acct-timeout", "Accounting-Response", "", False),
                    ("acct-mixed", "Accounting-Response", "", False),
                    ("acct-no-reply", "Accounting-Response", "", False),
                    ("acct-bad-verify", "Accounting-Response", "", False),
                    ("acct-docker-failure", "Accounting-Response", "", False),
                    ("acct-stderr-header", "Accounting-Response", "", False),
                    ("acct-missing-summary", "Accounting-Response", "", False),
                    ("acct-lost-summary", "Accounting-Response", "", False),
                    ("acct-ok", "observe", "", True),
                    ("acct-no-reply", "observe", "", True),
                    ("acct-bad-verify", "observe", "", False),
                    ("acct-timeout", "observe", "", False),
                    ("acct-diagnostic", "observe", "", False),
                    ("acct-failure", "observe", "", False)):
                with self.subTest(mode=mode, expected=expected):
                    marker.unlink(missing_ok=True)
                    env = {**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
                           "TMPDIR": str(fixture_tmp), "FIXTURE_SECRET": secret,
                           "FIXTURE_PASSWORD": password, "FIXTURE_READER": str(reader),
                           "FIXTURE_MARKER": str(marker), "FIXTURE_MODE": mode}
                    if mode.startswith("acct-"):
                        env.update(CI="true", LAB_ACCOUNTING_ORDER_ACK="isolated-ci")
                        call = "lab_radius_accounting_observe" if expected == "observe" else "lab_radius_accounting"
                        args = ["bash", "-c", 'set -euo pipefail; source "$1"; ' + call,
                                "bash", str(HELPER)]
                        packet = (b'User-Name = "lab_0123456789ab"\n'
                                  b'Acct-Status-Type = Interim-Update\n'
                                  b'Acct-Input-Gigawords = 1\nAcct-Output-Octets = 7\n')
                    else:
                        args = ["bash", "-c", 'set -euo pipefail; source "$1"; lab_radius_pap "$2" "$3" "$4" "$5"',
                                "bash", str(HELPER), "lab_0123456789ab", password, expected, rate]
                        packet = None
                    if mode == "acct-input-empty":
                        packet = b""
                    result = subprocess.run(args, input=packet, env=env,
                                            capture_output=True, timeout=10)
                    self.assertEqual(marker.is_file(), mode not in (
                        "acct-docker-failure", "acct-input-dropped", "acct-input-truncated", "acct-input-empty"))
                    self.assertEqual(result.returncode == 0, ok)
                    if expected == "observe" and ok:
                        self.assertEqual(result.stdout, b"NO_REPLY\n" if mode == "acct-no-reply" else b"ACK\n")
                        self.assertEqual(result.stderr, b"")
                    elif ok:
                        self.assertEqual(result.stdout + result.stderr, b"")
                    else:
                        reasons = {
                            "diagnostic": "RESPONSE_HEADER_MISSING", "wrongrate": "RATE_LIMIT_INVALID",
                            "duplicate": "RESPONSE_HEADER_MULTIPLE", "timeout": "CLIENT_TIMEOUT",
                            "reject": "CLIENT_FAILED", "acct-diagnostic": "RESPONSE_HEADER_MISSING",
                            "acct-duplicate": "RESPONSE_HEADER_MULTIPLE", "acct-wrong": "RESPONSE_TYPE_INVALID",
                            "acct-failure": "CLIENT_FAILED", "acct-timeout": "CLIENT_TIMEOUT",
                            "acct-mixed": "RESPONSE_HEADER_MULTIPLE", "acct-no-reply": "NO_REPLY",
                            "acct-bad-verify": "RESPONSE_VERIFICATION_FAILED",
                            "acct-docker-failure": "CONTAINER_OR_TRANSPORT_FAILED",
                            "acct-no-request": "CLIENT_NO_REQUEST",
                            "acct-input-dropped": "REQUEST_LENGTH_MISMATCH",
                            "acct-input-truncated": "REQUEST_LENGTH_MISMATCH",
                            "acct-input-empty": "REQUEST_EMPTY",
                            "acct-stderr-header": "RESPONSE_HEADER_MISSING",
                            "acct-missing-summary": "ACCOUNTING_SUMMARY_INVALID",
                            "acct-lost-summary": "ACCOUNTING_SUMMARY_INVALID",
                        }
                        transport = "acct" if mode.startswith("acct-") else "auth"
                        self.assertEqual(result.stdout, b"")
                        self.assertEqual(result.stderr,
                            f"LAB_RADIUS_EXCHANGE_FAILED mode={transport} reason={reasons[mode]}\n".encode())
                    self.assertNotIn(secret.encode(), result.stdout + result.stderr)
                    self.assertNotIn(password.encode(), result.stdout + result.stderr)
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

    def test_accounting_smokes_use_shared_protected_transport(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        for name in ("accounting-wire-smoke.sh", "lab-sessions-smoke.sh"):
            source = (ROOT / "scripts" / name).read_text()
            self.assertIn("source scripts/lab-radius-pap.sh", source)
            self.assertIn("| lab_radius_accounting", source)
            self.assertNotIn("radclient", source)
            self.assertLess(source.index("set +x"), source.index("source .env"))
            self.assertIn("run: bash scripts/" + name, ci)
