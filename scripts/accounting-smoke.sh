#!/usr/bin/env bash
# Test-only SQL and optional isolated wire fixture for the canonical usage report.
# This does NOT exercise actual RouterOS or quota enforcement.
set +x
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:-}" in
  "") [[ "$#" == 0 && "${GITHUB_ACTIONS:-}" != true ]] || { echo 'CI requires wire acceptance' >&2; exit 1; }; wire_class=0 ;;
  --wire-class-loss)
    [[ "$#" == 1 && "${CI:-}" == true && "${GITHUB_ACTIONS:-}" == true && "${LAB_CLASS_REPORT_ACK:-}" == isolated-ci ]] || {
      echo 'Isolated Class report acknowledgement required' >&2; exit 1;
    }
    docker compose config --format json | python3 scripts/validate_lab_compose.py
    wire_class=1 ;;
  *) echo 'Unknown accounting report argument' >&2; exit 1 ;;
esac
[[ -f .env ]] || { echo 'Run scripts/setup.sh first' >&2; exit 1; }
set -a; source .env; set +a
: "${ADMIN_USER:?}" "${ADMIN_PASSWORD:?}"
API=http://127.0.0.1:8080/api
plan_id='' username='' other_username=''
cleanup() {
  local fixture
  for fixture in "$username" "$other_username"; do
    if [[ "$fixture" =~ ^lab_[a-f0-9]{12}$ ]]; then
      docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$fixture" <<'SQL' >/dev/null || true
DELETE FROM radacct WHERE username=:'username';
DELETE FROM radcheck WHERE username=:'username';
DELETE FROM radusergroup WHERE username=:'username';
DELETE FROM app_lab_accounts WHERE username=:'username';
SQL
    fi
  done
  if [[ -n "$plan_id" ]]; then
    docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v plan_id="$plan_id" <<'SQL' >/dev/null || true
DELETE FROM radgroupreply WHERE groupname='plan-'||replace(:'plan_id','-','');
DELETE FROM app_plans WHERE id=:'plan_id'::uuid;
SQL
  fi
}
trap cleanup EXIT
plan_json=$(curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" -H 'Content-Type: application/json' \
  -d "{\"name\":\"Accounting lab $(date +%s)-$$\",\"downloadKbps\":1024,\"uploadKbps\":256}" "$API/plans")
plan_id=$(printf '%s' "$plan_json" | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
account_json=$(curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" -H 'Content-Type: application/json' \
  -d "{\"planId\":\"$plan_id\"}" "$API/lab-accounts")
username=$(printf '%s' "$account_json" | python3 -c 'import json,sys;print(json.load(sys.stdin)["username"])')
[[ "$username" =~ ^lab_[a-f0-9]{12}$ ]] || { echo 'Invalid lab username' >&2; exit 1; }

# Registered account without any accounting rows returns a non-final zero snapshot.
curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$API/lab-accounts/$username/usage" | python3 -c '
import json,sys
r=json.load(sys.stdin)
assert r["username"] == sys.argv[1], r
for key in ("uploadBytes","downloadBytes","totalBytes","sessions","openSessions","staleSessions","anomalousSessions","observedNas","duplicateCandidateGroups","overlapCandidateIdentities"):
    assert r[key] == 0, (key,r)
assert r["latestAccountingAt"] is None, r
assert r["reportIsFinal"] is False and r["billingVerified"] is False and r["quotaEnforced"] is False, r
' "$username"
echo 'Registered laboratory account without sessions returns non-final zero snapshot PASS'

reconciliation="$API/lab-accounts/$username/reconciliation"
check_no_candidates() {
  curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$reconciliation" | python3 -c '
import json,sys
r=json.load(sys.stdin)
assert r["username"]==sys.argv[1] and r["groups"]==[],r
assert r["hasMore"] is False and r["limit"]==100 and r["labOnly"] is True,r
assert r["overlapIdentities"]==[] and r["overlapHasMore"] is False,r
assert r["reconciliationApplied"] is False and r["billingVerified"] is False and r["quotaEnforced"] is False,r
' "$username"
}
check_no_candidates

# Two separate NAS addresses + two unique sessions. A row stores cumulative,
# not incremental counters; a repeated Interim-Update updates the same row.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
INSERT INTO radacct
  (acctsessionid, acctuniqueid, username, nasipaddress,
   acctstarttime, acctupdatetime, acctstoptime, acctinputoctets, acctoutputoctets)
VALUES
  ('acct-1', md5(:'username' || '-nas1'), :'username', '10.255.70.10'::inet,
   now()-interval '2 minutes', now()-interval '1 minute', now()-interval '1 minute', 1000, 3000),
  ('acct-2', md5(:'username' || '-nas2'), :'username', '10.255.70.11'::inet,
   now()-interval '1 minute', now(), NULL, 3, 7);
SQL

verify() {
  local expected_open="$1" expected_up="$2" expected_down="$3" expected_anomalies="$4" expected_final="$5"
  local response
  response=$(curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$API/lab-accounts/$username/usage")
  printf '%s' "$response" | python3 -c '
import json,sys
r=json.load(sys.stdin)
up, down, active, anomalies, final=(int(x) for x in sys.argv[1:6])
assert int(r["uploadBytes"]) == up, r
assert int(r["downloadBytes"]) == down, r
assert int(r["totalBytes"]) == up+down, r
assert r["sessions"]==2 and r["observedNas"]==2, r
assert r["openSessions"]==active and r["staleSessions"]==0, r
assert r["anomalousSessions"]==anomalies, r
assert r["duplicateCandidateGroups"]==0 and r["overlapCandidateIdentities"]==0, r
assert r["reportIsFinal"] == bool(final), r
assert r["billingVerified"] is False and r["quotaEnforced"] is False, r
' "$expected_up" "$expected_down" "$expected_open" "$expected_anomalies" "$expected_final"
}
verify 1 1003 3007 0 0
# Repeating a cumulative interim snapshot must not add the same bytes twice.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctinputoctets=3, acctoutputoctets=7, acctupdatetime=now()
 WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 1 1003 3007 0 0
# Once both sessions are stopped, the snapshot is closed, NOT billing-certified.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctstoptime=now() WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 0 1003 3007 0 1
# Invalid negative device counters must flag an anomaly, not produce negative usage.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctinputoctets=-1 WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 0 1000 3007 1 0
# Missing counters are unknown, not evidence of zero consumption or a final report.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctinputoctets=NULL, acctoutputoctets=NULL
 WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 0 1000 3000 1 0
curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$API/lab-sessions?username=$username&state=all" | python3 -c '
import json,sys
rows=json.load(sys.stdin)["sessions"]
r=next(x for x in rows if x["sessionId"]=="acct-2")
assert r["classification"]=="anomaly" and r["uploadBytes"] is None and r["downloadBytes"] is None, r
'
# More than one anomaly on the same row must still count only one session.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctinputoctets=NULL, acctoutputoctets=-1
 WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 0 1000 3000 1 0
# Known zero is valid, unlike NULL.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
UPDATE radacct SET acctinputoctets=0, acctoutputoctets=0
 WHERE username=:'username' AND acctsessionid='acct-2';
SQL
verify 0 1000 3000 0 1

# Same owner/NAS/session ID and exact start is a candidate, not proof.
# Controls with another NAS or another start must remain separate.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
INSERT INTO radacct
 (acctsessionid, acctuniqueid, username, nasipaddress, acctstarttime, acctupdatetime,
  acctstoptime, acctinputoctets, acctoutputoctets)
SELECT a.acctsessionid, md5(:'username' || f.suffix), a.username,
 CASE WHEN f.suffix='-other-nas-control' THEN '10.255.70.11'::inet ELSE a.nasipaddress END,
 a.acctstarttime + f.shift, a.acctupdatetime + f.shift, a.acctstoptime + f.shift, f.up, f.down
FROM radacct a CROSS JOIN (VALUES
 ('-duplicate-candidate', interval '0 seconds', 1000, 3000),
 ('-other-start-control', interval '1 second', 1, 2),
 ('-other-nas-control', interval '0 seconds', 3, 4)
) f(suffix,shift,up,down)
WHERE a.username=:'username' AND a.acctuniqueid=md5(:'username' || '-nas1');
SQL
curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$API/lab-accounts/$username/usage" | python3 -c '
import json,sys
r=json.load(sys.stdin)
assert r["sessions"]==5 and r["openSessions"]==0 and r["anomalousSessions"]==0, r
assert r["observedNas"]==2 and r["duplicateCandidateGroups"]==1, r
assert r["overlapCandidateIdentities"]==1, r
assert r["uploadBytes"]==2004 and r["downloadBytes"]==6006 and r["totalBytes"]==8010, r
assert r["reportIsFinal"] is False and r["billingVerified"] is False and r["quotaEnforced"] is False, r
assert "تكرارها" in r["warning"], r
'
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
DELETE FROM radacct WHERE username=:'username' AND acctuniqueid IN
 (md5(:'username' || '-duplicate-candidate'), md5(:'username' || '-other-start-control'),
  md5(:'username' || '-other-nas-control'));
SQL
verify 0 1000 3000 0 1
echo 'ACCOUNTING_DUPLICATE_CANDIDATE_REPORT_PASS groups=1 controls=2 raw_totals_preserved=true billing_ready=false'

# A bounded evidence page must not silently pretend to be complete.
# 101 distinct groups, two rows per group, all confined to this fixture.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
INSERT INTO radacct
 (acctsessionid,acctuniqueid,username,nasipaddress,acctstarttime,acctupdatetime,
  acctstoptime,acctsessiontime,acctinputoctets,acctoutputoctets)
SELECT 'reconcile-limit-'||g,md5(:'username'||'-reconcile-limit-'||g||'-'||n),
 :'username','192.0.2.247'::inet,
 timestamp with time zone '2020-01-01 00:00:00+00'+g*interval '1 second',
 timestamp with time zone '2020-01-01 00:01:00+00'+g*interval '1 second',
 timestamp with time zone '2020-01-01 00:01:00+00'+g*interval '1 second',
 60,1,2
FROM generate_series(1,101) g CROSS JOIN generate_series(1,2) n;
SQL
curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$reconciliation" | python3 -c '
import json,sys
r=json.load(sys.stdin)
assert r["hasMore"] is True and r["limit"]==100 and len(r["groups"])==100,r
assert [g["sessionId"] for g in r["groups"]]==["reconcile-limit-"+str(i) for i in range(101,1,-1)]
assert all(g["rows"]==2 and g["evidence"]=="identical-closed-snapshots" and g["rawUploadBytes"]==2 and g["rawDownloadBytes"]==4 for g in r["groups"])
assert r["reconciliationApplied"] is False and r["billingVerified"] is False
'
# Exact page boundary and evidence quality: NULL counters are unknown, not
# identical valid snapshots, and distinct cumulative counters are mixed.
# Mutate only the previously inserted synthetic rows by their unique keys.
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
UPDATE radacct SET acctinputoctets=NULL
 WHERE username=:'username' AND nasipaddress='192.0.2.247'::inet
 AND acctuniqueid IN (md5(:'username'||'-reconcile-limit-101-1'),md5(:'username'||'-reconcile-limit-101-2'));
UPDATE radacct SET acctinputoctets=3
 WHERE username=:'username' AND nasipaddress='192.0.2.247'::inet
 AND acctuniqueid=md5(:'username'||'-reconcile-limit-100-1');
DELETE FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.247'::inet
 AND acctsessionid='reconcile-limit-1';
SQL
verify_reconciliation_boundary() {
  local expected="$1"
  curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$reconciliation" | python3 -c '
import json,sys
r=json.load(sys.stdin)
n=int(sys.argv[2])
assert r["username"]==sys.argv[1] and len(r["groups"])==n,r
assert r["hasMore"] is False and r["limit"]==100 and r["labOnly"] is True,r
assert r["reconciliationApplied"] is False and r["billingVerified"] is False and r["quotaEnforced"] is False,r
assert [g["sessionId"] for g in r["groups"]]==["reconcile-limit-"+str(i) for i in range(101,101-n,-1)]
missing,mixed,*controls=r["groups"]
for g in (missing,mixed):
    assert g["rows"]==2 and g["openRows"]==0 and g["evidence"]=="mixed-or-incomplete-snapshots",g
assert (missing["anomalousRows"],missing["rawUploadBytes"],missing["rawDownloadBytes"])==(2,0,4),missing
assert (mixed["anomalousRows"],mixed["rawUploadBytes"],mixed["rawDownloadBytes"])==(0,4,4),mixed
assert all(g["rows"]==2 and g["openRows"]==0 and g["anomalousRows"]==0 and g["evidence"]=="identical-closed-snapshots" and g["rawUploadBytes"]==2 and g["rawDownloadBytes"]==4 for g in controls)
' "$username" "$expected"
}
verify_reconciliation_boundary 100
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.247'::inet
 AND acctsessionid='reconcile-limit-2';
SQL
verify_reconciliation_boundary 99
echo 'ACCOUNTING_RECONCILIATION_BOUNDARY_PASS groups=99,100,101 null_not_identical=true mixed_counters=true'
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.247'::inet
 AND acctsessionid IN (SELECT 'reconcile-limit-'||g FROM generate_series(1,101) g);
SQL
check_no_candidates
verify 0 1000 3000 0 1
echo 'ACCOUNTING_RECONCILIATION_PAGE_PASS groups=101 returned=100 has_more=true'

# Two registered synthetic users with an identical candidate grouping key.
# The second account must never affect the first account's report.
other_json=$(curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" -H 'Content-Type: application/json' \
  -d "{\"planId\":\"$plan_id\"}" "$API/lab-accounts")
candidate_username=$(printf '%s' "$other_json" | python3 -c 'import json,sys;print(json.load(sys.stdin)["username"])')
[[ "$candidate_username" =~ ^lab_[a-f0-9]{12}$ && "$candidate_username" != "$username" ]] || {
  echo 'Invalid independent fixture username' >&2; exit 1;
}
other_username="$candidate_username"
python3 scripts/reconciliation-isolation-fixture.py "$username" "$other_username"
# The helper deletes only its synthetic shared-key accounting rows.
check_no_candidates
verify 0 1000 3000 0 1

if (( wire_class )); then
  source scripts/lab-radius-pap.sh
  sid="report_$(openssl rand -hex 8)"
  # Encode printable synthetic payloads as binary Class, not a secret.
  new_token() {
    local payload
    payload=$(openssl rand -hex 8) || return 1
    [[ "$payload" =~ ^[a-f0-9]{16}$ ]] || return 1
    printf '0x61693a'
    printf '%s' "$payload" | od -An -v -tx1 | tr -d '[:space:]'
  }
  class_a=$(new_token)
  class_b=$(new_token)
  [[ "$sid" =~ ^report_[a-f0-9]{16}$ && "$class_a" =~ ^0x61693a[a-f0-9]{32}$ &&
     "$class_b" =~ ^0x61693a[a-f0-9]{32}$ && "$class_a" != "$class_b" ]]
  base=$(($(date +%s)-240))
  wire_report() {
    local token="$1" stage="$2" offset="$3" duration="$4" up="$5" down="$6"
    {
      printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\n' "$username" "$sid"
      if [[ -n "$token" ]]; then printf 'Class = %s\n' "$token"; fi
      printf 'NAS-IP-Address = 192.0.2.246\nNAS-Port = 9\n'
      printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
      printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
    } | lab_radius_accounting
  }
  verify_class_report() {
    curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$API/lab-accounts/$username/usage" | python3 -c '
import json,sys
r=json.load(sys.stdin)
user=sys.argv[1]
sessions,active,groups,up,down,final=map(int,sys.argv[2:8])
overlap=int(sys.argv[8]) if len(sys.argv)>8 else 0
expected={"username":user,"sessions":sessions,"openSessions":active,
          "duplicateCandidateGroups":groups,"overlapCandidateIdentities":overlap,"uploadBytes":up,"downloadBytes":down,
          "totalBytes":up+down,"observedNas":3,"staleSessions":0,"anomalousSessions":0,
          "reportIsFinal":bool(final),"billingVerified":False,"quotaEnforced":False}
for key,value in expected.items():
    assert r[key]==value, (key,r[key],value)
assert ("تكرارها" in r["warning"]) == (groups>0)
if overlap>0 and groups==0:
    assert "متداخلة" in r["warning"], r
' "$username" "$@"
  }
  verify_evidence() {
    curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$reconciliation" | python3 -c '
import json,sys,ipaddress
r=json.load(sys.stdin)
assert r["username"]==sys.argv[1] and r["hasMore"] is False and r["limit"]==100,r
assert r["labOnly"] is True and r["reconciliationApplied"] is False,r
assert r["billingVerified"] is False and r["quotaEnforced"] is False,r
assert len(r["groups"])==1,r
g=r["groups"][0]
assert g["sessionId"]==sys.argv[2] and ipaddress.ip_interface(g["nasIp"])==ipaddress.ip_interface("192.0.2.246/32"),g
assert g["rows"]==2 and g["anomalousRows"]==0,g
assert (g["evidence"],g["openRows"],g["rawUploadBytes"],g["rawDownloadBytes"])==(sys.argv[3],*map(int,sys.argv[4:])),g
' "$username" "$sid" "$@"
  }
  # First prove independent cycles with the same NAS/session ID are not
  # duplicate candidates when their starts differ.
  wire_report "$class_a" Start 0 0 0 0
  wire_report "$class_a" Stop 30 30 50 70
  verify_class_report 3 0 0 1050 3070 1
  wire_report "$class_b" Start 60 0 0 0
  wire_report "$class_b" Interim-Update 90 30 100 200
  verify_class_report 4 1 0 1150 3270 0
  check_no_candidates
  # Dropping Class creates another cumulative snapshot for the second cycle.
  wire_report "" Interim-Update 120 60 200 400
  verify_class_report 5 2 1 1350 3670 0
  verify_evidence mixed-or-incomplete-snapshots 2 300 600
  wire_report "" Stop 150 90 300 600
  verify_class_report 5 1 1 1450 3870 0
  verify_evidence mixed-or-incomplete-snapshots 1 400 800
  wire_report "$class_b" Stop 150 90 300 600
  verify_class_report 5 0 1 1650 4270 0
  wire_report "$class_b" Stop 150 90 300 600
  verify_class_report 5 0 1 1650 4270 0
  verify_evidence identical-closed-snapshots 0 600 1200
  # Verify actual keys and the exact cumulative snapshots. Equal totals
  # alone are insufficient; independent cycle data must remain intact.
  wire_rows=$(docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
      -v username="$username" -v sid="$sid" -v base="$base" <<'SQL'
SELECT count(*)::text||'|'||count(DISTINCT acctuniqueid)::text||'|'||
 count(*) FILTER (WHERE extract(epoch from acctstarttime)::bigint=:'base'::bigint
   AND extract(epoch from acctstoptime)::bigint=:'base'::bigint+30
   AND acctsessiontime=30 AND acctinputoctets=50 AND acctoutputoctets=70)::text||'|'||
 count(*) FILTER (WHERE extract(epoch from acctstarttime)::bigint=:'base'::bigint+60
   AND extract(epoch from acctstoptime)::bigint=:'base'::bigint+150
   AND acctsessiontime=90 AND acctinputoctets=300 AND acctoutputoctets=600)::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'sid'
 AND nasipaddress='192.0.2.246'::inet;
SQL
)
  [[ "$wire_rows" == '3|3|1|2' ]] || { echo 'Class report wire snapshots differ' >&2; exit 1; }
  docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius \
      -v username="$username" -v sid="$sid" <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND acctsessionid=:'sid'
 AND nasipaddress='192.0.2.246'::inet;
SQL
  verify 0 1000 3000 0 1
  check_no_candidates
  echo 'ACCOUNTING_RECONCILIATION_EVIDENCE_PASS read_only=true identical_not_proof=true'
  echo 'ACCOUNTING_CLASS_WIRE_REPORT_PASS stages=6 independent_cycles=2 duplicate_groups=1 raw_totals_preserved=true billing_ready=false quota_enforced=false'

  # Preserve the characterized exact-start blind spot, but block formal
  # closure with a separate closed-interval overlap indicator.
  sid="report_$(openssl rand -hex 8)"
  drift_class=$(new_token)
  [[ "$sid" =~ ^report_[a-f0-9]{16}$ && "$drift_class" =~ ^0x61693a[a-f0-9]{32}$ ]]
  wire_report "$drift_class" Start 0 0 0 0
  wire_report "$drift_class" Interim-Update 30 30 100 200
  verify_class_report 3 1 0 1100 3200 0
  wire_report "" Stop 90 89 300 600
  verify_class_report 4 1 0 1400 3800 0
  check_no_candidates
  wire_report "$drift_class" Stop 90 90 300 600
  verify_class_report 4 0 0 1600 4200 0 1
  wire_report "" Stop 90 89 300 600
  verify_class_report 4 0 0 1600 4200 0 1
  curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" "$reconciliation" | python3 -c '
import json,sys,ipaddress,datetime
r=json.load(sys.stdin)
assert r["username"]==sys.argv[1] and r["groups"]==[] and r["hasMore"] is False,r
assert r["overlapHasMore"] is False and len(r["overlapIdentities"])==1,r
assert r["labOnly"] is True and r["reconciliationApplied"] is False and r["billingVerified"] is False and r["quotaEnforced"] is False,r
g=r["overlapIdentities"][0]
assert set(g)=={"nasIp","sessionId","laterStartedAt","priorEndAt"},g
assert g["sessionId"]==sys.argv[2] and ipaddress.ip_interface(g["nasIp"])==ipaddress.ip_interface("192.0.2.246/32"),g
def epoch(value):
    dt=datetime.datetime.fromisoformat(value.replace("Z","+00:00"))
    return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() if dt.tzinfo is None else dt.timestamp())
assert epoch(g["laterStartedAt"])==int(sys.argv[3])+1 and epoch(g["priorEndAt"])==int(sys.argv[3])+90,g
' "$username" "$sid" "$base"
  drift_rows=$(docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
      -v username="$username" -v sid="$sid" -v base="$base" <<'SQL'
SELECT count(*)::text||'|'||count(DISTINCT acctuniqueid)::text||'|'||
 count(*) FILTER (WHERE extract(epoch from acctstarttime)::bigint=:'base'::bigint
   AND extract(epoch from acctstoptime)::bigint=:'base'::bigint+90
   AND acctsessiontime=90 AND acctinputoctets=300 AND acctoutputoctets=600)::text||'|'||
 count(*) FILTER (WHERE extract(epoch from acctstarttime)::bigint=:'base'::bigint+1
   AND extract(epoch from acctstoptime)::bigint=:'base'::bigint+90
   AND acctsessiontime=89 AND acctinputoctets=300 AND acctoutputoctets=600)::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'sid'
 AND nasipaddress='192.0.2.246'::inet;
SQL
)
  [[ "$drift_rows" == '2|2|1|1' ]] || { echo 'Class start drift snapshots differ' >&2; exit 1; }
  docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius \
      -v username="$username" -v sid="$sid" <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND acctsessionid=:'sid'
 AND nasipaddress='192.0.2.246'::inet;
SQL
  verify 0 1000 3000 0 1
  check_no_candidates
  echo 'ACCOUNTING_OVERLAP_EVIDENCE_PASS identities=1 raw_rows_preserved=true read_only=true'
  echo 'ACCOUNTING_CLASS_START_DRIFT_GUARDED delta_seconds=1 rows=2 exact_candidates=0 overlap_identities=1 raw_totals_preserved=true billing_ready=false quota_enforced=false'
fi

code=$(curl -sS -o /dev/null -w '%{http_code}' "$API/lab-accounts/$username/usage")
[[ "$code" == 401 ]] || { echo 'Accounting endpoint missing auth' >&2; exit 1; }
code=$(curl -sS -u "$ADMIN_USER:$ADMIN_PASSWORD" -o /dev/null -w '%{http_code}' "$API/lab-accounts/invalid/usage")
[[ "$code" == 400 ]] || { echo 'Invalid username accepted' >&2; exit 1; }
code=$(curl -sS -u "$ADMIN_USER:$ADMIN_PASSWORD" -o /dev/null -w '%{http_code}' "$API/lab-accounts/lab_000000000000/usage")
[[ "$code" == 404 ]] || { echo 'Nonexistent username accepted' >&2; exit 1; }

# Disabled lab accounts retain their historical report. Disable through the API,
# then remove only the random fixture account to simulate orphaned accounting.
curl -fsS -u "$ADMIN_USER:$ADMIN_PASSWORD" -X POST "$API/lab-accounts/$username/disable" >/dev/null
verify 0 1000 3000 0 1
echo 'Disabled laboratory account retains historical usage snapshot PASS'
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
DELETE FROM app_lab_accounts WHERE username=:'username' AND active=false;
SQL
rows=$(docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username';
SQL
)
[[ "$rows" == 2 ]] || { echo 'Missing orphaned accounting fixture' >&2; exit 1; }
code=$(curl -sS -u "$ADMIN_USER:$ADMIN_PASSWORD" -o /dev/null -w '%{http_code}' "$API/lab-accounts/$username/usage")
[[ "$code" == 404 ]] || { echo 'Orphaned accounting exposed without a registered lab account' >&2; exit 1; }
echo 'Orphaned accounting rows excluded from usage API PASS'
for path in "$reconciliation" "$API/lab-accounts/invalid/reconciliation" "$API/lab-accounts/lab_000000000000/reconciliation"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "$path")
  [[ "$code" == 401 ]] || { echo 'Reconciliation endpoint missing auth' >&2; exit 1; }
done
code=$(curl -sS -u "$ADMIN_USER:$ADMIN_PASSWORD" -o /dev/null -w '%{http_code}' "$reconciliation")
[[ "$code" == 404 ]] || { echo 'Orphaned reconciliation evidence exposed' >&2; exit 1; }
code=$(curl -sS -u "$ADMIN_USER:$ADMIN_PASSWORD" -o /dev/null -w '%{http_code}' "$API/lab-accounts/invalid/reconciliation")
[[ "$code" == 400 ]] || { echo 'Invalid reconciliation username accepted' >&2; exit 1; }

echo 'Phase 3A cumulative accounting from two NASes PASS (report-only)'
