"""Characterization control-flow tests; the mock is not FreeRADIUS evidence."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/accounting-order-smoke.sh'
MOCK = r'''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
p = Path(os.environ['ORDER_STATE'])
rows = json.loads(p.read_text()) if p.exists() else {}
args = sys.argv[1:]
body = sys.stdin.read()
if args == ['packet']:
    a = dict(line.split(' = ', 1) for line in body.splitlines())
    k = a['Acct-Session-Id'].strip('"')
    assert a['NAS-IP-Address'] == '10.255.70.21'
    t, d, u, v = (int(a[x]) for x in ('Event-Timestamp','Acct-Session-Time','Acct-Input-Octets','Acct-Output-Octets'))
    stage = a['Acct-Status-Type']
    old = rows.get(k)
    if old is None:
        rows[k] = [1,u,v,d,t-d,t,t if stage == 'Stop' else 'NULL']
    elif os.environ.get('ORDER_FAIL_TRANSPORT') == '1' and stage == 'Interim-Update' and old[6] != 'NULL':
        sys.exit(1)
    elif os.environ.get('ORDER_REGRESSION') == '1' and stage == 'Interim-Update' and old[6] == 'NULL' and t < old[5] and d == 60:
        old[1:4] = [u,v,d]; old[5] = t
    elif os.environ.get('ORDER_PARTIAL_REGRESSION') == '1' and stage == 'Interim-Update' and old[6] == 'NULL' and d == 245:
        old[1:4] = [u,v,d]; old[5] = t
    elif os.environ.get('ORDER_REUSE_MUTATION') == '1' and stage == 'Interim-Update' and old[6] != 'NULL' and d == 60 and u == 700:
        old[1:4] = [u,v,d]; old[5] = t
    elif os.environ.get('ORDER_DISTINCT_CONTROL_LOST') == '1' and stage == 'Stop' and old[6] == 'NULL' and u == 1000:
        pass
    elif stage != 'Start' and old[6] == 'NULL' and t >= old[5] and d >= old[3] and u >= old[1] and v >= old[2]:
        old[1:4] = [u,v,d]; old[5] = t
        if stage == 'Stop': old[6] = t
    p.write_text(json.dumps(rows))
    print('ACK')
else:
    assert args[:6] == ['compose','exec','-T','db','psql','-X'], args
    if 'DELETE FROM radacct' in body:
        assert any(x.startswith('username=lab_') for x in args)
        if os.environ.get('ORDER_FAIL_CLEANUP') == '1': sys.exit(1)
        p.write_text('{}')
    else:
        assert 'nasipaddress=' in body
        k = next(x.split('=',1)[1] for x in args if x.startswith('session_id='))
        print('|'.join(map(str,rows[k])))
'''

class AccountingOrderChecks(unittest.TestCase):
    def test_characterization_control_flow_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / 'scripts'; scripts.mkdir()
            shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
            (root / '.env').write_text('RADIUS_SECRET=' + 'a'*48 + '\n')
            (scripts / 'lab-radius-pap.sh').write_text(
                'lab_radius_accounting() { local r; r=$(docker packet) && [[ "$r" == ACK ]]; }\n'
                'lab_radius_accounting_observe() { docker packet; }\n')
            mock = root / 'docker'; mock.write_text(MOCK); mock.chmod(0o700)
            state = root / 'state.json'
            env = {**os.environ,'PATH': str(root)+os.pathsep+os.environ['PATH'],
                   'CI':'true','LAB_ACCOUNTING_ORDER_ACK':'isolated-ci','ORDER_STATE':str(state)}
            for fail in ('0','1'):
                result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,'ORDER_FAIL_CLEANUP':fail},capture_output=True,text=True,timeout=45)
                self.assertEqual(result.returncode, int(fail), result.stderr)
                if fail == '0':
                    self.assertIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS cases=16 changed=0 missing_replies=0 billing_ready=false',result.stdout)
                    self.assertIn('ACCOUNTING_SESSION_REUSE_CHARACTERIZED cases=4 same_key_usage_suppressed=true billing_ready=false',result.stdout)
                    self.assertIn('DISTINCT_KEY_CONTROL: new usage retained separately; prior snapshot unchanged',result.stdout)
                else:
                    self.assertNotIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS',result.stdout)
                    self.assertNotIn('ACCOUNTING_SESSION_REUSE_CHARACTERIZED',result.stdout)
                    self.assertIn('Synthetic accounting cleanup failed',result.stderr)
                for label in ('FALLING_UPLOAD_ONLY', 'FALLING_DOWNLOAD_ONLY', 'FALLING_DURATION_ONLY',
                              'DUPLICATE_INTERIM', 'OLD_STOP_HIGH_COUNTERS_OPEN'):
                    self.assertIn(label + ': PRESERVED', result.stdout)
                self.assertIn('OLD_INTERIM: PRESERVED',result.stdout)
                self.assertIn('INTERIM_AFTER_STOP: PRESERVED',result.stdout)
                self.assertNotIn('a'*48,result.stdout+result.stderr)
                if fail == '0': self.assertEqual(state.read_text(),'{}')
            result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,'ORDER_FAIL_TRANSPORT':'1'},capture_output=True,text=True,timeout=45)
            self.assertEqual(result.returncode,1)
            self.assertNotIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS',result.stdout)
            self.assertIn('Synthetic accounting response failed: Interim-Update offset=270',result.stderr)
            self.assertEqual(state.read_text(),'{}')
            result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,'ORDER_REGRESSION':'1'},capture_output=True,text=True,timeout=45)
            self.assertEqual(result.returncode,1)
            self.assertIn('OLD_INTERIM: CHANGED',result.stdout)
            self.assertNotIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS',result.stdout)
            self.assertEqual(state.read_text(),'{}')
            result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,'ORDER_PARTIAL_REGRESSION':'1'},capture_output=True,text=True,timeout=45)
            self.assertEqual(result.returncode,1)
            self.assertIn('FALLING_UPLOAD_ONLY: CHANGED',result.stdout)
            self.assertNotIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS',result.stdout)
            self.assertEqual(state.read_text(),'{}')
            for fault in ('ORDER_REUSE_MUTATION', 'ORDER_DISTINCT_CONTROL_LOST'):
                with self.subTest(fault=fault):
                    result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,fault:'1'},capture_output=True,text=True,timeout=45)
                    self.assertEqual(result.returncode,1)
                    self.assertNotIn('ACCOUNTING_ORDER_ACCEPTANCE_PASS',result.stdout)
                    self.assertNotIn('ACCOUNTING_SESSION_REUSE_CHARACTERIZED',result.stdout)
                    self.assertEqual(state.read_text(),'{}')
            result = subprocess.run(['bash',str(scripts / SCRIPT.name)],env={**env,'LAB_ACCOUNTING_ORDER_ACK':''},capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,2)

if __name__ == '__main__': unittest.main()
