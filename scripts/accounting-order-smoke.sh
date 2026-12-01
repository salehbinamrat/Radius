#!/usr/bin/env bash
# A02.02B strict acceptance: synthetic packets against an isolated CI stack.
# Passing is not billing certification.
set +x
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
[[ "${CI:-}" == true && "${LAB_ACCOUNTING_ORDER_ACK:-}" == isolated-ci ]] || {
  echo 'Refusing accounting order probe outside disposable CI' >&2; exit 2;
}
[[ -f .env ]] || { echo 'Missing laboratory configuration' >&2; exit 1; }
set -a; source .env; set +a
: "${RADIUS_SECRET:?}"
source scripts/lab-radius-pap.sh
username="lab_$(openssl rand -hex 6)"
[[ "$username" =~ ^lab_[a-f0-9]{12}$ ]]
base=$(($(date +%s)-900))
[[ "$base" -gt 0 && "$base" -lt 4294966995 ]]
sequence=0
risks=0
cases=0
acceptance_ready=0
reuse_observed=0
cleanup() {
  local rc=$?
  trap - EXIT
  if ! docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius -v username="$username" <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username';
SQL
  then
    echo 'Synthetic accounting cleanup failed' >&2
    rc=1
  fi
  if [[ "$rc" == 0 && "$acceptance_ready" == 1 ]]; then
    printf 'ACCOUNTING_ORDER_ACCEPTANCE_PASS cases=%s changed=0 missing_replies=0 billing_ready=false\n' "$cases"
    printf 'ACCOUNTING_SESSION_REUSE_CHARACTERIZED cases=%s same_key_usage_suppressed=true billing_ready=false\n' "$reuse_observed"
  fi
  exit "$rc"
}
trap cleanup EXIT
new_session() {
  session_id="order_$(openssl rand -hex 8)"
  [[ "$session_id" =~ ^order_[a-f0-9]{16}$ ]]
  sequence=$((sequence+1))
}
send() {
  local stage="$1" offset="$2" duration="$3" up="$4" down="$5"
  printf 'Sending %s offset=%s\n' "$stage" "$offset"
  {
    printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\n' "$username" "$session_id"
    printf 'NAS-IP-Address = 10.255.70.21\nNAS-Port = 9\n'
    printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
    printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
  } | lab_radius_accounting || { echo "Synthetic accounting response failed: $stage offset=$offset" >&2; exit 1; }
}
snapshot() {
  local value
  value=$(docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
    -v username="$username" -v session_id="$session_id" <<'SQL'
SELECT COUNT(*)::text || '|' || COALESCE(MAX(acctinputoctets)::text,'NULL') || '|' ||
 COALESCE(MAX(acctoutputoctets)::text,'NULL') || '|' ||
 COALESCE(MAX(acctsessiontime)::text,'NULL') || '|' ||
 COALESCE(MAX(EXTRACT(EPOCH FROM acctstarttime))::bigint::text,'NULL') || '|' ||
 COALESCE(MAX(EXTRACT(EPOCH FROM acctupdatetime))::bigint::text,'NULL') || '|' ||
 COALESCE(MAX(EXTRACT(EPOCH FROM acctstoptime))::bigint::text,'NULL')
FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id'
 AND nasipaddress='10.255.70.21'::inet;
SQL
  )
  [[ "$value" =~ ^1\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+\|[0-9]+\|(NULL|[0-9]+)$ ]] || {
    echo 'Unexpected accounting row count or incomplete snapshot' >&2; exit 1;
  }
  printf '%s\n' "$value"
}
expect_snapshot() {
  local expected="$1" actual="$2"
  [[ "$actual" == "$expected" ]] || { echo 'Reference snapshot does not match transmitted event' >&2; exit 1; }
}
compare() {
  local label="$1" before="$2" after="$3"
  cases=$((cases+1))
  if [[ "$before" == "$after" ]]; then
    printf '%s: PRESERVED\n' "$label"
  else
    risks=$((risks+1))
    printf '%s: CHANGED before=%s after=%s\n' "$label" "$before" "$after"
  fi
}
# Fields: row count | upload | download | duration | start epoch | update epoch | stop epoch.
new_session
send Start 0 0 0 0
send Interim-Update 120 120 1000 2000
before=$(snapshot)
expect_snapshot "1|1000|2000|120|$base|$((base+120))|NULL" "$before"
send Interim-Update 60 60 100 200
compare OLD_INTERIM "$before" "$(snapshot)"
# Older timestamp with larger counters must not replace the newer snapshot.
send Interim-Update 90 90 2000 3000
compare OLD_INTERIM_HIGH_COUNTERS "$before" "$(snapshot)"
# Duplicate Start on an open session cannot reset its timestamps.
send Start 30 0 0 0
compare DUPLICATE_START_OPEN "$before" "$(snapshot)"
# A newer timestamp with falling counters is a separate risk from delayed delivery.
send Interim-Update 180 180 1500 2500
before=$(snapshot)
expect_snapshot "1|1500|2500|180|$base|$((base+180))|NULL" "$before"
send Interim-Update 240 240 10 20
compare FALLING_COUNTERS "$before" "$(snapshot)"
# Independently regress each cumulative dimension while the others grow.
send Interim-Update 245 245 1499 2600
compare FALLING_UPLOAD_ONLY "$before" "$(snapshot)"
send Interim-Update 246 246 1600 2499
compare FALLING_DOWNLOAD_ONLY "$before" "$(snapshot)"
send Interim-Update 247 179 1600 2600
compare FALLING_DURATION_ONLY "$before" "$(snapshot)"
send Interim-Update 180 180 1500 2500
compare DUPLICATE_INTERIM "$before" "$(snapshot)"
send Stop 170 170 1900 2900
compare OLD_STOP_HIGH_COUNTERS_OPEN "$before" "$(snapshot)"
send Stop 250 250 10 20
compare FALLING_STOP_OPEN "$before" "$(snapshot)"
send Stop 300 300 2000 3000
closed=$(snapshot)
expect_snapshot "1|2000|3000|300|$base|$((base+300))|$((base+300))" "$closed"
send Interim-Update 270 270 1600 2600
compare INTERIM_AFTER_STOP "$closed" "$(snapshot)"
before=$(snapshot)
send Stop 300 300 2000 3000
compare DUPLICATE_STOP "$before" "$(snapshot)"
before=$(snapshot)
send Stop 260 260 1000 1500
compare OLD_STOP "$before" "$(snapshot)"

new_session
send Stop 300 180 300 600
closed=$(snapshot)
expect_snapshot "1|300|600|180|$((base+120))|$((base+300))|$((base+300))" "$closed"
cases=$((cases+1))
echo 'STOP_WITHOUT_START: reconstructed snapshot (not certified)'
send Start 120 0 0 0
compare START_AFTER_STOP "$closed" "$(snapshot)"

new_session
send Interim-Update 180 60 50 70
current=$(snapshot)
expect_snapshot "1|50|70|60|$((base+120))|$((base+180))|NULL" "$current"
cases=$((cases+1))
echo 'INTERIM_WITHOUT_START: reconstructed snapshot (not certified)'
[[ "$sequence" == 3 ]]
# A02.03A: characterize a new logical session using the exact same identity
# attributes after a prior Stop. ACK does not mean that new usage was stored.
# Keep the existing 16 strict cases distinct from this known limitation.
new_session
send Start 0 0 0 0
send Interim-Update 60 60 100 200
send Stop 120 120 200 400
prior_id="$session_id"
prior_closed=$(snapshot)
expect_snapshot "1|200|400|120|$base|$((base+120))|$((base+120))" "$prior_closed"
send Start 180 0 0 0
expect_snapshot "$prior_closed" "$(snapshot)"
reuse_observed=$((reuse_observed+1))
echo 'SAME_KEY_NEW_START: prior closed snapshot retained; new lifecycle not represented'
send Interim-Update 240 60 700 900
expect_snapshot "$prior_closed" "$(snapshot)"
reuse_observed=$((reuse_observed+1))
echo 'SAME_KEY_NEW_INTERIM: acknowledged usage not represented'
send Stop 300 120 1000 1500
expect_snapshot "$prior_closed" "$(snapshot)"
reuse_observed=$((reuse_observed+1))
echo 'SAME_KEY_NEW_STOP: acknowledged usage not represented'
# Positive control: a distinct Acct-Session-Id with the same user and NAS
# must retain its own independent cumulative snapshot.
new_session
[[ "$session_id" != "$prior_id" ]]
send Start 180 0 0 0
send Interim-Update 240 60 700 900
send Stop 300 120 1000 1500
expect_snapshot "1|1000|1500|120|$((base+180))|$((base+300))|$((base+300))" "$(snapshot)"
session_id="$prior_id"
expect_snapshot "$prior_closed" "$(snapshot)"
reuse_observed=$((reuse_observed+1))
echo 'DISTINCT_KEY_CONTROL: new usage retained separately; prior snapshot unchanged'
[[ "$sequence" == 5 && "$reuse_observed" == 4 ]]
[[ "$risks" == 0 ]] || { echo "Accounting order acceptance failed: changed=$risks" >&2; exit 1; }
[[ "$cases" == 16 ]] || { echo "Unexpected accounting case count: $cases" >&2; exit 1; }
# The EXIT handler emits the acceptance marker only after successful cleanup.
acceptance_ready=1
