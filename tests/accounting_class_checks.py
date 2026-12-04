"""Control-flow regression for the synthetic Class probe; not protocol evidence."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/accounting-class-smoke.sh"
MOCK = r'''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
state = Path(os.environ["CLASS_STATE"])
rows = json.loads(state.read_text()) if state.exists() else {}
fault = os.environ.get("CLASS_FAULT", "")
args = sys.argv[1:]
body = sys.stdin.read()
if args == ["compose", "exec", "-T", "radius", "/usr/local/bin/radius-health-probe.sh"]:
    print("raw diagnostic mock, must not be exposed")
    sys.exit(int(fault == "reuse_transport_unresponsive"))
if args == ["packet"]:
    a = dict(line.split(" = ", 1) for line in body.splitlines())
    token = a.get("Class", "")
    session = a["Acct-Session-Id"].strip('"')
    key = (token or "fallback") + ":" + session
    assert a["NAS-IP-Address"] in ("192.0.2.243", "192.0.2.244")
    owner = a["User-Name"].strip('"')
    assert not token or (token.startswith("0x61693a") and len(token) == 40)
    if fault == "class_loss" and not token:
        key = next(k for k,r in rows.items() if r[1] == session)
    t, d, up, down = [int(a[x]) for x in ("Event-Timestamp", "Acct-Session-Time", "Acct-Input-Octets", "Acct-Output-Octets")]
    stage = a["Acct-Status-Type"]
    if stage == "Start" and rows:
        offset = t - next(iter(rows.values()))[0]
        if (fault == "late_transport" and offset == 360
                or fault in ("reuse_transport", "reuse_transport_unresponsive") and offset == 600):
            sys.exit(1)
    if fault == "transport": sys.exit(1)
    if fault == "collision": key = session
    if fault == "reuse_collision" and stage == "Start" and rows and t == next(iter(rows.values()))[0]+600: key = next(iter(rows))
    if not rows: base = t
    else: base = next(iter(rows.values()))[0]
    offset = t-base
    old = rows.get(key)
    if old is None:
        rows[key] = [base, session, a["NAS-IP-Address"], offset-d, offset,
                     offset if stage == "Stop" else "NULL", d, up, down, owner]
    elif old[5] == "NULL" and stage != "Start" and (
            (old[9] == owner and old[2] == a["NAS-IP-Address"]) or fault == "scope"):

        old[4:9] = [offset, offset if stage == "Stop" else "NULL", d, up, down]
    if fault == "replay" and stage == "Stop" and offset == 120 and len(rows) == 2:
        for other in rows.values():
            if other[5] == "NULL": other[7] = 1
    state.write_text(json.dumps(rows))
    print("ACK")
else:
    assert args[:6] == ["compose","exec","-T","db","psql","-X"]
    assert any(x.startswith("username=lab_") for x in args)
    if "DELETE FROM radacct" in body:
        if "acctsessionid=:'reuse_session_id'" in body:
            sid = next(x.split("=",1)[1] for x in args if x.startswith("reuse_session_id="))
            assert "username=:'username'" in body
            state.write_text(json.dumps({k:r for k,r in rows.items() if r[1] != sid}))
        else:
            assert "username IN (:'username', :'other_user')" in body and "acctsessionid IN (:'session_id', :'original_session_id', :'reuse_session_id')" in body
            if fault == "cleanup": sys.exit(1)
            if fault != "residue": state.write_text("{}")
    elif "count(*) FILTER" in body:
        sid = next(x.split("=",1)[1] for x in args if x.startswith("session_id="))
        old = next(x.split("=",1)[1] for x in args if x.startswith("original_session_id="))
        print(str(sum(r[1]==sid for r in rows.values()))+"|"+str(sum(r[1]==old for r in rows.values()))+"|"+str(len(rows)))
    elif "count(DISTINCT" in body:
        sid = next(x.split("=",1)[1] for x in args if x.startswith("session_id="))
        if "acctsessionid IN" in body:
            ids = {x.split("=",1)[1] for x in args if x.startswith(("original_session_id=","reuse_session_id="))}
            selected = [r for r in rows.values() if r[1] in ids]
        else:
            selected = [r for r in rows.values() if r[1] == sid]
        result = str(len(selected))+"|"+str(len(selected))
        if "sum(acctinputoctets)" in body:
            result += "|" + str(sum(r[7] for r in selected)) + "|" + str(sum(r[8] for r in selected))
            if fault == "totals": result = "2|2|300|600"
        elif fault == "keys" and "acctsessionid IN" not in body: result = "2|1"
        print(result)
    elif "acctuniqueid=md5(" in body:
        sid = next(x.split("=",1)[1] for x in args if x.startswith("session_id="))
        print(sum(r[1] == sid for r in rows.values()) if fault != "literal_hash" else 0)
    elif "SELECT count(*)" in body:
        print(1 if fault == "occupied" else len(rows))
    else:
        assert "host(nasipaddress)" in body and "acctstarttime" in body
        sid = next(x.split("=",1)[1] for x in args if x.startswith("session_id="))
        for row in sorted((r for r in rows.values() if r[1] == sid), key=lambda r:(r[3],r[7])):
            print("|".join(map(str,row[1:9])))
'''

class AccountingClassChecks(unittest.TestCase):
    def test_control_flow(self):
        for fault, code, error in (
                ("", 0, ""), ("outside", 2, "outside disposable CI"),
                ("occupied", 1, "identity already in use"),
                ("literal_hash", 1, "Class literal hash regression failed"), ("transport", 1, "transport failed"), ("late_transport", 1, "current_rows|original_rows|distinct_keys=0|2|2"),
                ("reuse_transport", 1, "current_rows|original_rows|distinct_keys=0|1|1"),
                ("reuse_transport_unresponsive", 1, "current_rows|original_rows|distinct_keys=0|1|1"),
                ("reuse_collision", 1, "Class reused literal hash regression failed"), ("collision", 1, "snapshot differs"),
                ("replay", 1, "snapshot differs"), ("scope", 1, "snapshot differs"),
                ("keys", 1, "distinct key control failed"),
                ("class_loss", 1, "snapshot differs"),
                ("totals", 1, "characterization totals differ"),
                ("cleanup", 1, "cleanup failed"), ("residue", 1, "cleanup verification failed")):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scripts = root / "scripts"
                scripts.mkdir()
                shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
                (root / ".env").write_text("RADIUS_SECRET="+"a"*48+"\n")
                (scripts / "lab-radius-pap.sh").write_text(
                    'lab_radius_accounting() { local r; r=$(docker packet) && [[ "$r" == ACK ]]; }\n'
                    'lab_radius_accounting_observe() { docker packet; }\n')
                mock = root / "docker"
                mock.write_text(MOCK)
                mock.chmod(0o700)
                state = root / "state.json"
                env = {**os.environ, "PATH": str(root)+os.pathsep+os.environ["PATH"],
                       "CI": "true", "LAB_ACCOUNTING_CLASS_ACK": "" if fault == "outside" else "isolated-ci",
                       "CLASS_STATE": str(state), "CLASS_FAULT": fault}
                result = subprocess.run(["bash", str(scripts / SCRIPT.name)], env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual("ACCOUNTING_CLASS_IDENTITY_CHARACTERIZED cycles=2 replays=2 distinct_keys=2 billing_ready=false"
                                 in result.stdout, code == 0)
                self.assertEqual("ACCOUNTING_CLASS_REUSED_TOKEN_CONTROL distinct_session_ids=2 exact_rows=2 billing_ready=false"
                                 in result.stdout, code == 0)
                self.assertEqual("ACCOUNTING_CLASS_SCOPE_PRESERVED mismatches=6 billing_ready=false"
                                 in result.stdout, code == 0)
                self.assertEqual("ACCOUNTING_CLASS_LOSS_CHARACTERIZED cases=3 rows=2 double_count_risk=true billing_ready=false"
                                 in result.stdout, code == 0)
                if error: self.assertIn(error, result.stderr)
                if fault in ("transport", "late_transport", "reuse_transport", "reuse_transport_unresponsive"):
                    status = "UNVERIFIED" if fault == "reuse_transport_unresponsive" else "VERIFIED"
                    self.assertIn(f"CLASS_STRICT_FAILURE_STATUS_SERVER {status}", result.stderr)
                else:
                    self.assertNotIn("CLASS_STRICT_FAILURE_STATUS_SERVER", result.stderr)
                self.assertNotIn("raw diagnostic mock", result.stdout+result.stderr)
                self.assertNotIn("a"*48, result.stdout+result.stderr)
                if fault in ("outside", "occupied"):
                    self.assertFalse(state.exists())
                elif fault not in ("cleanup", "residue"):
                    self.assertEqual(state.read_text(), "{}")

    def test_ci_requires_real_probe(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("LAB_ACCOUNTING_CLASS_ACK: isolated-ci", ci)
        self.assertIn("run: bash scripts/accounting-class-smoke.sh", ci)
        self.assertIn('packet "$@" | lab_radius_accounting', SCRIPT.read_text())
        self.assertIn('CLASS_REUSED_TOKEN_EARLY_CONTROL_PASS', SCRIPT.read_text())
        self.assertIn('CLASS_STRICT_FAILURE_COUNTS', SCRIPT.read_text())
        self.assertIn('packet "$@" | LAB_ACCOUNTING_ORDER_ACK=isolated-ci lab_radius_accounting_observe', SCRIPT.read_text())
