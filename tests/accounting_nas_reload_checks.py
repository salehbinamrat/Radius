"""Exercise reload probe safety and control flow; not a substitute for real RADIUS."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/accounting-nas-reload-smoke.sh"
MOCK = r'''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
state = Path(os.environ["RELOAD_STATE"])
fault = os.environ.get("RELOAD_FAULT", "")
rows = json.loads(state.read_text()) if state.exists() else {}
args = sys.argv[1:]
body = sys.stdin.read()
if args == ["packet"]:
    attrs = dict(line.split(" = ", 1) for line in body.splitlines())
    assert attrs["NAS-IP-Address"] == "192.0.2.241"
    event = attrs["Acct-Status-Type"]
    assert event in ("Accounting-On", "Accounting-Off")
    if fault == "transport": sys.exit(1)
    # Fixture model: timestamps expressed as offsets, not production evidence.
    offset = 150 if event == "Accounting-On" else 300
    for row in rows.values():
        nas, start, update, stop, duration, up, down = row
        if nas == attrs["NAS-IP-Address"] and stop == "NULL" and offset >= max(start, update) and offset - start >= duration:
            row[2:5] = [offset, offset, offset-start]
    if event == "Accounting-On" and fault == "start": rows["a-old"][1] = 1
    if event == "Accounting-On" and fault == "nas": rows["d-other-nas"][0] = "192.0.2.241"
    if event == "Accounting-On" and fault == "counter": rows["a-old"][5] = 101
    state.write_text(json.dumps(rows))
    print("ACK")
else:
    assert args[:6] == ["compose","exec","-T","db","psql","-X"]
    assert any(x.startswith("username=lab_") for x in args)
    if "DELETE FROM radacct" in body:
        assert "username=:'username'" in body and "nasipaddress IN" in body
        if fault == "cleanup": sys.exit(1)
        if fault != "residue":
            state.write_text("{}")
    elif "SELECT count(*)" in body:
        if "OR username" in body and fault == "occupied":
            print(1)
        else:
            print(len(rows))
    elif "INSERT INTO radacct" in body:
        assert not rows
        state.write_text(json.dumps({
            "a-old": ["192.0.2.241",0,60,"NULL",60,100,200],
            "b-newer-update": ["192.0.2.241",0,200,"NULL",200,300,400],
            "c-newer-start": ["192.0.2.241",180,200,"NULL",20,500,600],
            "d-other-nas": ["192.0.2.242",0,60,"NULL",60,700,800],
            "e-duration": ["192.0.2.241",0,60,"NULL",180,900,1000]}))
    else:
        assert "host(nasipaddress)" in body and "acctstarttime" in body
        for key,row in sorted(rows.items()):
            print("|".join(map(str,[key]+row)))
'''

class AccountingNasReloadChecks(unittest.TestCase):
    def test_success_and_fail_closed_probe(self):
        for fault, expected, diagnostic in (
                ("", 0, ""),
                ("outside", 2, "outside disposable CI"),
                ("occupied", 1, "addresses already in use"),
                ("transport", 1, "NAS reload transport failed"),
                ("start", 1, "snapshot differs"),
                ("nas", 1, "snapshot differs"),
                ("counter", 1, "snapshot differs"),
                ("cleanup", 1, "cleanup failed"),
                ("residue", 1, "cleanup verification failed")):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scripts = root / "scripts"
                scripts.mkdir()
                shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
                (root / ".env").write_text("RADIUS_SECRET=" + "a"*48 + "\n")
                (scripts / "lab-radius-pap.sh").write_text(
                    'lab_radius_accounting() { local r; r=$(docker packet) && [[ "$r" == ACK ]]; }\n')
                mock = root / "docker"
                mock.write_text(MOCK)
                mock.chmod(0o700)
                state = root / "state.json"
                env = {**os.environ, "PATH": str(root)+os.pathsep+os.environ["PATH"],
                       "CI": "true", "LAB_ACCOUNTING_RELOAD_ACK": "" if fault == "outside" else "isolated-ci",
                       "RELOAD_STATE": str(state), "RELOAD_FAULT": fault}
                result = subprocess.run(["bash", str(scripts / SCRIPT.name)], env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected, result.stderr)
                marker = "NAS_RELOAD_MONOTONIC_ACCEPTANCE_PASS events=2 rows=5 billing_ready=false"
                self.assertEqual(marker in result.stdout, expected == 0)
                if diagnostic:
                    self.assertIn(diagnostic, result.stderr)
                self.assertNotIn("a"*48, result.stdout+result.stderr)
                if fault in ("outside", "occupied"):
                    self.assertFalse(state.exists())
                elif fault not in ("cleanup", "residue"):
                    self.assertEqual(state.read_text(), "{}")
