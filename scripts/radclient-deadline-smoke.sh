#!/usr/bin/env bash
# Client-only acceptance against a synthetic loopback UDP responder.
set +x
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "${CI:-}" == true && "${GITHUB_ACTIONS:-}" == true && "${LAB_RADCLIENT_DEADLINE_ACK:-}" == isolated-ci ]] || {
  echo 'Isolated radclient acceptance acknowledgement required' >&2; exit 1;
}
docker compose config --format json | python3 scripts/validate_lab_compose.py
docker compose exec -T radius python3 - <<'PY'
import hashlib
import os
import re
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

assert re.fullmatch(r"[a-f0-9]{64}", Path("/opt/share/radius-build/local-radclient-patch-sha256").read_text().strip())
# Synthetic secret, distinct from service credentials. Only file paths on argv.
with tempfile.TemporaryDirectory() as tmp:
    secret = os.urandom(24).hex().encode()
    key = Path(tmp) / "secret"
    key.write_bytes(secret + b"\n")
    key.chmod(0o600)
    packet = Path(tmp) / "request"
    packet.write_text('User-Name = "lab_0123456789ab"\nAcct-Status-Type = Start\nAcct-Session-Id = "deadline-fixture"\n')
    packet.chmod(0o600)
    for reply_expected in (True, False):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            server.settimeout(5)
            port = server.getsockname()[1]
            with subprocess.Popen(["radclient", "-x", "-s", "-r", "1", "-t", "3",
                                   "-S", str(key), "-f", str(packet), f"127.0.0.1:{port}", "acct"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    data, addr = server.recvfrom(4096)
                    assert len(data) >= 20 and data[0] == 4
                    assert struct.unpack("!H", data[2:4])[0] == len(data)
                    assert hashlib.md5(data[:4] + bytes(16) + data[20:] + secret).digest() == data[4:20]
                    if reply_expected:
                        time.sleep(1.1)
                        assert proc.poll() is None, "client exited before delayed response"
                        header = bytes((5, data[1])) + struct.pack("!H", 20)
                        server.sendto(header + hashlib.md5(header + data[4:20] + secret).digest(), addr)
                    out, err = proc.communicate(timeout=7)
                    # Never expose raw radclient output.
                    if reply_expected:
                        assert proc.returncode == 0
                        assert len(re.findall(rb"^Received Accounting-Response\b", out, re.M)) == 1
                        expected = (1, 0, 0, 1, 0)
                    else:
                        assert proc.returncode == 1
                        assert b"Received " not in out
                        assert re.search(rb"No reply from server for ID [0-9]+ socket [0-9]+", out + err)
                        expected = (0, 0, 1, 0, 0)
                    for field, value in zip(("Accepted", "Rejected", "Lost", "Passed filter", "Failed filter"), expected):
                        assert re.findall(rb"(?m)^\s*" + field.encode() + rb"\s*:\s*(\d+)\s*$", out) == [str(value).encode()]
                    server.settimeout(0.15)
                    try:
                        server.recvfrom(4096)
                    except socket.timeout:
                        pass
                    else:
                        raise AssertionError("single-attempt client resent packet")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
print("RADCLIENT_SINGLE_ATTEMPT_DEADLINE_PASS delayed_verified_reply=true explicit_lost=true attempts=1")
PY
