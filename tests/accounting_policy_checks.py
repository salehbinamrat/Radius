"""Exercise the native query transformer without downloading upstream code."""
import importlib.util
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("policy", ROOT / "radius/accounting-policy.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def fixture():
    reload_query = ("UPDATE ${....acct_table1} SET AcctSessionTime = "
                    "(${....event_timestamp_epoch} - EXTRACT(EPOCH FROM(AcctStartTime))) "
                    "WHERE AcctStopTime IS NULL "
                    "AND NASIPAddress= '%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}' "
                    "AND AcctStartTime <= ${....event_timestamp}")
    blocks = ["unrelated before\n",
              '\t\taccounting-on {\n\t\t\tquery = "' + reload_query + '"\n'
              '\t\t\t-query = "INSERT INTO nasreload"\n\t\t}\n',
              '\t\taccounting-off {\n\t\t\tquery = "${..accounting-on.query}"\n\t\t}\n']
    for stage, count in policy.STAGES.items():
        tail = "DO UPDATE SET AcctStartTime = now()" if stage == "start" else "DO NOTHING"
        insert = "INSERT INTO " + "${....acct_table1}" + " VALUES (1) ON CONFLICT (AcctUniqueId) " + tail
        blocks.append('\t\t' + stage + ' {\n\t\t\tquery = "' + insert + '"\n')
        blocks.extend('\t\t\tquery = "UPDATE old"\n' for _ in range(count-1))
        blocks.append('\t\t\t-query = "UPDATE disabled"\n\t\t}\n')
    return ''.join(blocks) + "unrelated after\n"


class AccountingPolicyChecks(unittest.TestCase):
    def test_transformation_fail_closed_and_preserves_unrelated(self):
        source = fixture()
        result = policy.transform(source)
        self.assertTrue(result.startswith("unrelated before\n"))
        self.assertTrue(result.endswith("unrelated after\n"))
        self.assertNotIn("UPDATE old", result)
        self.assertNotIn("UPDATE disabled", result)
        self.assertEqual(result.count("AS prior"), 3)
        self.assertEqual(result.count("WHERE prior.acctstoptime IS NULL"), 2)
        self.assertEqual(result.count("AND EXCLUDED.acctupdatetime >= COALESCE"), 2)
        for field in ("acctinputoctets", "acctoutputoctets"):
            self.assertEqual(result.count("AND EXCLUDED." + field + " >= GREATEST"), 2)
        self.assertEqual(result.count("SET acctuniqueid = acctuniqueid"), 2)
        self.assertIn("DO UPDATE SET acctuniqueid = prior.acctuniqueid", result)
        self.assertIn("acctstoptime = EXCLUDED.acctstoptime", result)
        with self.assertRaises(ValueError):
            policy.transform(source.replace("DO NOTHING", "DO UPDATE", 1))
        with self.assertRaises(ValueError):
            policy.transform(result)
        with self.assertRaises(ValueError):
            policy.transform(source.replace('\t\tstop {', '\t\tmissing {'))
        with self.assertRaises(ValueError):
            policy.transform(source.replace('\t\t\t-query = "UPDATE disabled"\n', '', 1))

    def test_conflict_and_fallback_require_the_same_stored_scope(self):
        result = policy.transform(fixture())
        for field in ("username", "nasipaddress", "acctsessionid"):
            self.assertEqual(result.count("prior." + field + " IS NOT DISTINCT FROM EXCLUDED." + field), 3)
            self.assertEqual(result.count("AND " + field + " IS NOT DISTINCT FROM "), 2)
        self.assertEqual(result.count("AND username IS NOT DISTINCT FROM '%{SQL-User-Name}'"), 2)
        self.assertIn("AND nasipaddress IS NOT DISTINCT FROM '%{%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}:-0.0.0.0}'::inet", result)
        self.assertIn("AND nasipaddress IS NOT DISTINCT FROM '%{%{NAS-IPv6-Address}:-%{NAS-IP-Address}}'::inet", result)
        self.assertEqual(result.count("AND acctsessionid IS NOT DISTINCT FROM '%{Acct-Session-Id}'"), 2)

    def test_nas_reload_scope_and_fail_closed_layout(self):
        source = fixture()
        result = policy.transform(source)
        self.assertIn("AND ${....event_timestamp} >= COALESCE(AcctUpdateTime, AcctStartTime)", result)
        self.assertIn(">= GREATEST(COALESCE(AcctSessionTime, 0), 0)", result)
        self.assertIn("WHERE AcctStopTime IS NULL", result)
        self.assertIn("AND NASIPAddress= ", result)
        self.assertIn('query = "${..accounting-on.query}"', result)
        self.assertIn('-query = "INSERT INTO nasreload"', result)
        for broken in (source.replace("AND NASIPAddress=", "AND OtherAddress="),
                       source.replace("AcctStartTime <= ", "AcctStartTime < "),
                       source.replace("${..accounting-on.query}", "SELECT 1"),
                       source.replace("accounting-on {", "other-on {"),
                       source.replace("AcctSessionTime = ", "AcctSessionTime = 0 + ")):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                policy.transform(broken)
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("run: bash scripts/accounting-nas-reload-smoke.sh", ci)
        self.assertIn("LAB_ACCOUNTING_RELOAD_ACK: isolated-ci", ci)

    def test_build_and_strict_real_acceptance(self):
        docker = (ROOT / "radius/Dockerfile").read_text()
        self.assertIn("python3 /tmp/accounting-policy.py /opt/etc/raddb/mods-config/sql/main/postgresql/queries.conf", docker)
        self.assertIn("!accounting-policy.py", (ROOT / "radius/.dockerignore").read_text())
        smoke = (ROOT / "scripts/accounting-order-smoke.sh").read_text()
        self.assertNotIn("lab_radius_accounting_observe", smoke)
        self.assertIn('[[ "$risks" == 0 ]]', smoke)
        self.assertIn("cases=%s changed=0 missing_replies=0 billing_ready=false", smoke)
        self.assertIn('[[ "$cases" == 16 ]]', smoke)
        self.assertIn('[[ "$sequence" == 5 && "$reuse_observed" == 4 ]]', smoke)
        self.assertIn('same_key_usage_suppressed=true billing_ready=false', smoke)
        for marker in ("OLD_INTERIM_HIGH_COUNTERS", "DUPLICATE_START_OPEN", "FALLING_STOP_OPEN",
                       "FALLING_UPLOAD_ONLY", "FALLING_DOWNLOAD_ONLY", "FALLING_DURATION_ONLY",
                       "DUPLICATE_INTERIM", "OLD_STOP_HIGH_COUNTERS_OPEN"):
            self.assertIn(marker, smoke)


class ClassIdentityPolicyChecks(unittest.TestCase):
    def test_literal_guard_preserves_normal_formula_and_rejects_drift(self):
        old = '\t\tupdate request {\n\t\t\t&Acct-Unique-Session-Id := "%{md5:%{string:&Tmp-Octets-9},%{Acct-Session-ID}}"\n\t\t}\n'
        source = ('acct_unique {\n&Tmp-Octets-9 = "0x%{1}"\n' + old
                  + '&Tmp-String-9 !* ANY\n}\ninsert_acct_class {\n&Tmp-String-9 !* ANY\n}\n')
        result = policy.transform_class_identity(source)
        self.assertIn('if ("%{string:&Tmp-Octets-9}" =~ /^[[:space:]]*&/)', result)
        self.assertEqual(result.count('%{md5:%{string:&Tmp-Octets-9},%{Acct-Session-ID}}'), 1)
        self.assertEqual(result.count('%{md5:&Tmp-String-9}'), 1)
        self.assertEqual(result.count('&Tmp-String-9 !* ANY'), 2)
        for broken in (source.replace('md5:', 'sha1:'), source + old, result):
            with self.assertRaises(ValueError):
                policy.transform_class_identity(broken)
