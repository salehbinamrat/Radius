#!/usr/bin/env bash
# A02.02 characterization only: synthetic packets against an isolated CI stack.
# Findings are not a billing acceptance or a correction of FreeRADIUS queries.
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
missing_replies=0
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
  exit "$rc"
}
trap cleanup EXIT
new_session() {
  session_id="order_$(openssl rand -hex 8)"
  [[ "$session_id" =~ ^order_[a-f0-9]{16}$ ]]
  sequence=$((sequence+1))
}
send() {
  local stage="$1" offset="$2" duration="$3" up="$4" down="$5" policy="${6:-strict}" result
  printf 'Sending %s offset=%s policy=%s\n' "$stage" "$offset" "$policy"
  result=$({

    printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\n' "$username" "$session_id"
    printf 'NAS-IP-Address = 10.255.70.21\nNAS-Port = 9\n'
    printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
    printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
  } | if [[ "$policy" == observe ]]; then
    lab_radius_accounting_observe
  else
    lab_radius_accounting && printf 'ACK\n'
  fi) || { echo "Synthetic accounting response failed: $stage offset=$offset" >&2; exit 1; }
  case "$result" in
    ACK) ;;
    NO_REPLY)
      [[ "$policy" == observe ]] || exit 1
      missing_replies=$((missing_replies+1))
      printf 'NO_REPLY: %s offset=%s (adverse transport observation)\n' "$stage" "$offset"
      ;;
    *) echo 'Unrecognized accounting transport observation' >&2; exit 1 ;;
  esac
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
send Interim-Update 60 60 100 200 observe
compare OLD_INTERIM "$before" "$(snapshot)"
# A newer timestamp with falling counters is a separate risk from delayed delivery.
send Interim-Update 180 180 1500 2500
before=$(snapshot)
expect_snapshot "1|1500|2500|180|$base|$((base+180))|NULL" "$before"
send Interim-Update 240 240 10 20 observe
compare FALLING_COUNTERS "$before" "$(snapshot)"
send Stop 300 300 2000 3000
closed=$(snapshot)
expect_snapshot "1|2000|3000|300|$base|$((base+300))|$((base+300))" "$closed"
send Interim-Update 270 270 1600 2600 observe
compare INTERIM_AFTER_STOP "$closed" "$(snapshot)"
before=$(snapshot)
send Stop 300 300 2000 3000 observe
compare DUPLICATE_STOP "$before" "$(snapshot)"
before=$(snapshot)
send Stop 260 260 1000 1500 observe
compare OLD_STOP "$before" "$(snapshot)"

new_session
send Stop 300 180 300 600
closed=$(snapshot)
expect_snapshot "1|300|600|180|$((base+120))|$((base+300))|$((base+300))" "$closed"
echo 'STOP_WITHOUT_START: reconstructed snapshot (not certified)'
send Start 120 0 0 0 observe
compare START_AFTER_STOP "$closed" "$(snapshot)"

new_session
send Interim-Update 180 60 50 70
current=$(snapshot)
expect_snapshot "1|50|70|60|$((base+120))|$((base+180))|NULL" "$current"
echo 'INTERIM_WITHOUT_START: reconstructed snapshot (not certified)'
[[ "$sequence" == 3 ]]
printf 'ACCOUNTING_ORDER_CHARACTERIZATION_COMPLETE cases=8 changed=%s missing_replies=%s billing_ready=false\n' "$risks" "$missing_replies"
