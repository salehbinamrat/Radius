#!/usr/bin/env bash
# Probe existing upstream Class/Acct-Session-Id identity, not a production policy.
set +x
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
[[ "${CI:-}" == true && "${LAB_ACCOUNTING_CLASS_ACK:-}" == isolated-ci ]] || {
  echo 'Refusing Class identity probe outside disposable CI' >&2; exit 2;
}
[[ -f .env ]]
set -a; source .env; set +a
: "${RADIUS_SECRET:?}"
source scripts/lab-radius-pap.sh
username="lab_$(openssl rand -hex 6)"
other_user="lab_$(openssl rand -hex 6)"
[[ "$other_user" =~ ^lab_[a-f0-9]{12}$ && "$other_user" != "$username" ]]
session_id="class_$(openssl rand -hex 8)"
# Upstream Class prefix 'ai:' encoded as hex, followed by 16 random bytes.
# Deterministic regression: the 16-byte token is '&abcdefghijklmno'.
# A literal beginning with '&' must not be interpreted as an attribute name.
class_a="0x61693a266162636465666768696a6b6c6d6e6f"
class_b="0x61693a$(openssl rand -hex 16)"
[[ "$username" =~ ^lab_[a-f0-9]{12}$ && "$session_id" =~ ^class_[a-f0-9]{16}$ ]]
[[ "$class_a" =~ ^0x61693a[a-f0-9]{32}$ && "$class_b" =~ ^0x61693a[a-f0-9]{32}$ && "$class_a" != "$class_b" ]]
original_session_id="$session_id"
reuse_session_id="class_$(openssl rand -hex 8)"
[[ "$reuse_session_id" =~ ^class_[a-f0-9]{16}$ && "$reuse_session_id" != "$original_session_id" ]]
base=$(($(date +%s)-900))
[[ "$base" -gt 0 && "$base" -lt 4294966995 ]]
sql() {
  docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
    -v username="$username" -v other_user="$other_user" -v base="$base" -v session_id="$session_id" -v original_session_id="$original_session_id" -v reuse_session_id="$reuse_session_id"
}
count_rows() {
  sql <<'SQL'
SELECT count(*) FROM radacct WHERE username IN (:'username', :'other_user');
SQL
}
[[ "$(count_rows)" == 0 ]] || { echo 'Class fixture identity already in use' >&2; exit 1; }
ready=0
cleanup() {
  local rc=$? remaining
  trap - EXIT
  if ! sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username IN (:'username', :'other_user')
 AND acctsessionid IN (:'session_id', :'original_session_id', :'reuse_session_id');
SQL
  then
    echo 'Class fixture cleanup failed' >&2
    rc=1
  fi
  if ! remaining=$(count_rows) || [[ "$remaining" != 0 ]]; then
    echo 'Class fixture cleanup verification failed' >&2
    rc=1
  fi
  if [[ "$rc" == 0 && "$ready" == 1 ]]; then
    echo 'ACCOUNTING_CLASS_IDENTITY_CHARACTERIZED cycles=2 replays=2 distinct_keys=2 billing_ready=false'
    echo 'ACCOUNTING_CLASS_REUSED_TOKEN_CONTROL distinct_session_ids=2 exact_rows=2 billing_ready=false'
    echo 'ACCOUNTING_CLASS_SCOPE_PRESERVED mismatches=6 billing_ready=false'
    echo 'ACCOUNTING_CLASS_LOSS_CHARACTERIZED cases=3 rows=2 double_count_risk=true billing_ready=false'
  fi
  exit "$rc"
}
trap cleanup EXIT
packet() {
  local token="$1" stage="$2" offset="$3" duration="$4" up="$5" down="$6"
  local owner="${7:-$username}" nas="${8:-192.0.2.243}"
  printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\n' "$owner" "$session_id"
  if [[ -n "$token" ]]; then
    printf 'Class = %s\n' "$token"
  fi
  printf 'NAS-IP-Address = %s\nNAS-Port = 9\n' "$nas"
  printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
  printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
}
send_packet() {
  # On strict transport failure, collect only counts for synthetic identities.
  # No packet contents, raw SQL diagnostics, token or credential is logged.
  # A committed current row with NO_REPLY is different from a missing row.
  if ! packet "$@" | lab_radius_accounting; then
    echo "Class probe transport failed: $2 offset=$3" >&2
    local diagnostic
    if diagnostic=$(sql <<'SQL'
SELECT count(*) FILTER (WHERE acctsessionid=:'session_id')::text || '|' ||
       count(*) FILTER (WHERE acctsessionid=:'original_session_id')::text || '|' ||
       count(DISTINCT acctuniqueid)::text
FROM radacct WHERE username=:'username';
SQL
    ) && [[ "$diagnostic" =~ ^[0-9]+\|[0-9]+\|[0-9]+$ ]]; then
      printf 'CLASS_STRICT_FAILURE_COUNTS current_rows|original_rows|distinct_keys=%s\n' "$diagnostic" >&2
    else
      echo 'CLASS_STRICT_FAILURE_COUNTS unavailable' >&2
    fi
    # Separate reachability of the authenticated loopback status endpoint
    # from the accounting transport failure. This is one read-only probe,
    # not a retry; even a verified response leaves the strict test failed.
    if timeout 8s docker compose exec -T radius /usr/local/bin/radius-health-probe.sh >/dev/null 2>&1; then
      echo 'CLASS_STRICT_FAILURE_STATUS_SERVER VERIFIED' >&2
    else
      echo 'CLASS_STRICT_FAILURE_STATUS_SERVER UNVERIFIED' >&2
    fi
    exit 1
  fi
}
observe_mismatch() {
  local result
  result=$(packet "$@" | LAB_ACCOUNTING_ORDER_ACK=isolated-ci lab_radius_accounting_observe) ||
    { echo 'Class scope observation transport failed' >&2; exit 1; }
  [[ "$result" == ACK || "$result" == NO_REPLY ]] || exit 1
  printf 'Class scope mismatch observed: %s response=%s\n' "$2" "$result"
}
snapshot() {
  sql <<'SQL'
SELECT acctsessionid || '|' || host(nasipaddress) ||
 '|' || (EXTRACT(EPOCH FROM acctstarttime)::bigint - :'base'::bigint)::text ||
 '|' || (EXTRACT(EPOCH FROM acctupdatetime)::bigint - :'base'::bigint)::text ||
 '|' || COALESCE((EXTRACT(EPOCH FROM acctstoptime)::bigint - :'base'::bigint)::text,'NULL') ||
 '|' || acctsessiontime::text || '|' || acctinputoctets::text || '|' || acctoutputoctets::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id'
ORDER BY acctstarttime, acctinputoctets, acctuniqueid;
SQL
}
check() {
  local actual
  actual=$(snapshot)
  [[ "$actual" == "$1" ]] || { echo 'Class identity snapshot differs' >&2; exit 1; }
}
# Same user, NAS, port and Acct-Session-Id, but two independent Class values.
send_packet "$class_a" Start 0 0 0 0
[[ "$(sql <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id'
 AND acctuniqueid=md5('&abcdefghijklmno,'||acctsessionid);
SQL
)" == 1 ]] || { echo 'Class literal hash regression failed' >&2; exit 1; }
send_packet "$class_a" Interim-Update 60 60 100 200
send_packet "$class_a" Stop 120 120 200 400
first="$session_id|192.0.2.243|0|120|120|120|200|400"
check "$first"
# Isolate upstream Class + Acct-Session-Id hashing BEFORE the intentional
# scope mismatches. Keep the original late-reuse and Class-loss checks below.
session_id="$reuse_session_id"
send_packet "$class_a" Start 600 0 0 0
[[ "$(sql <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id'
 AND acctuniqueid=md5('&abcdefghijklmno,'||acctsessionid);
SQL
)" == 1 ]] || { echo 'Class reused literal hash regression failed' >&2; exit 1; }
echo 'CLASS_LITERAL_HASH_REGRESSION_PASS distinct_session_ids=2'
check "$session_id|192.0.2.243|600|600|NULL|0|0|0"
send_packet "$class_a" Stop 660 60 40 80
check "$session_id|192.0.2.243|600|660|660|60|40|80"
reuse_keys=$(sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text
FROM radacct WHERE username=:'username'
 AND acctsessionid IN (:'original_session_id', :'reuse_session_id');
SQL
)
[[ "$reuse_keys" == '2|2' && "$(count_rows)" == 2 ]] || {
  echo 'Class reused token distinct session control failed' >&2; exit 1;
}
# Remove only the verified independent synthetic control row. Existing
# counts and original negative/replay/loss assertions remain unchanged.
sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND acctsessionid=:'reuse_session_id';
SQL
session_id="$original_session_id"
check "$first"
[[ "$(count_rows)" == 1 ]] || { echo 'Class reuse fixture cleanup failed' >&2; exit 1; }
echo 'CLASS_REUSED_TOKEN_EARLY_CONTROL_PASS distinct_session_ids=2'
send_packet "$class_b" Start 180 0 0 0
send_packet "$class_b" Interim-Update 240 60 700 900
second_open="$session_id|192.0.2.243|180|240|NULL|60|700|900"
check "$first"$'\n'"$second_open"
# Same Class/session key with a different synthetic owner or NAS must
# not change the open snapshot or create a second foreign row.
for stage in Start Interim-Update Stop; do
  observe_mismatch "$class_b" "$stage" 250 70 800 1000 "$other_user" 192.0.2.243
  check "$first"$'\n'"$second_open"
  [[ "$(count_rows)" == 2 ]] || { echo 'Class scope row count differs' >&2; exit 1; }
  observe_mismatch "$class_b" "$stage" 260 80 900 1100 "$username" 192.0.2.244
  check "$first"$'\n'"$second_open"
  [[ "$(count_rows)" == 2 ]] || { echo 'Class scope row count differs' >&2; exit 1; }
done
# Old-cycle replay must not touch either the old closed row or the new open one.
send_packet "$class_a" Stop 120 120 200 400
check "$first"$'\n'"$second_open"
send_packet "$class_b" Stop 300 120 1000 1500
second_closed="$session_id|192.0.2.243|180|300|300|120|1000|1500"
check "$first"$'\n'"$second_closed"
send_packet "$class_b" Stop 300 120 1000 1500
check "$first"$'\n'"$second_closed"
keys=$(sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id';
SQL
)
[[ "$keys" == '2|2' ]] || { echo 'Class distinct key control failed' >&2; exit 1; }
# Characterization only: a device drops Class mid-cycle and later restores it.
# The existing fallback key differs from the Class key; cumulative snapshots
# can represent the SAME logical session twice. Never treat this as billing.
session_id="class_$(openssl rand -hex 8)"
[[ "$session_id" =~ ^class_[a-f0-9]{16}$ && "$session_id" != "$original_session_id" && "$session_id" != "$reuse_session_id" ]]
send_packet "$class_a" Start 360 0 0 0
send_packet "$class_a" Interim-Update 420 60 100 200
with_class="$session_id|192.0.2.243|360|420|NULL|60|100|200"
check "$with_class"
send_packet "" Interim-Update 480 120 200 400
without_class="$session_id|192.0.2.243|360|480|NULL|120|200|400"
check "$with_class"$'\n'"$without_class"
echo 'CLASS_MISSING_INTERIM: second cumulative snapshot observed'
send_packet "" Stop 540 180 300 600
without_class="$session_id|192.0.2.243|360|540|540|180|300|600"
check "$with_class"$'\n'"$without_class"
echo 'CLASS_MISSING_STOP: fallback closed; original still open'
send_packet "$class_a" Stop 540 180 300 600
closed="$session_id|192.0.2.243|360|540|540|180|300|600"
check "$closed"$'\n'"$closed"
echo 'CLASS_RESTORED_STOP: two equal closed cumulative snapshots'
totals=$(sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text ||
 '|' || sum(acctinputoctets)::text || '|' || sum(acctoutputoctets)::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id';
SQL
)
[[ "$totals" == '2|2|600|1200' && "$(count_rows)" == 4 ]] ||
  { echo 'Class loss characterization totals differ' >&2; exit 1; }
ready=1
