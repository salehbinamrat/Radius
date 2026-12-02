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
session_id="class_$(openssl rand -hex 8)"
# Upstream Class prefix 'ai:' encoded as hex, followed by 16 random bytes.
class_a="0x61693a$(openssl rand -hex 16)"
class_b="0x61693a$(openssl rand -hex 16)"
[[ "$username" =~ ^lab_[a-f0-9]{12}$ && "$session_id" =~ ^class_[a-f0-9]{16}$ ]]
[[ "$class_a" =~ ^0x61693a[a-f0-9]{32}$ && "$class_b" =~ ^0x61693a[a-f0-9]{32}$ && "$class_a" != "$class_b" ]]
base=$(($(date +%s)-900))
[[ "$base" -gt 0 && "$base" -lt 4294966995 ]]
sql() {
  docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
    -v username="$username" -v base="$base" -v session_id="$session_id"
}
count_rows() {
  sql <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username';
SQL
}
[[ "$(count_rows)" == 0 ]] || { echo 'Class fixture identity already in use' >&2; exit 1; }
ready=0
cleanup() {
  local rc=$? remaining
  trap - EXIT
  if ! sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id';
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
  fi
  exit "$rc"
}
trap cleanup EXIT
send() {
  local token="$1" stage="$2" offset="$3" duration="$4" up="$5" down="$6"
  printf 'Class probe %s offset=%s\n' "$stage" "$offset"
  {
    printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\nClass = %s\n' "$username" "$session_id" "$token"
    printf 'NAS-IP-Address = 192.0.2.243\nNAS-Port = 9\n'
    printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
    printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
  } | lab_radius_accounting || { echo "Class probe transport failed: $stage offset=$offset" >&2; exit 1; }
}
snapshot() {
  sql <<'SQL'
SELECT acctsessionid || '|' || host(nasipaddress) ||
 '|' || (EXTRACT(EPOCH FROM acctstarttime)::bigint - :'base'::bigint)::text ||
 '|' || (EXTRACT(EPOCH FROM acctupdatetime)::bigint - :'base'::bigint)::text ||
 '|' || COALESCE((EXTRACT(EPOCH FROM acctstoptime)::bigint - :'base'::bigint)::text,'NULL') ||
 '|' || acctsessiontime::text || '|' || acctinputoctets::text || '|' || acctoutputoctets::text
FROM radacct WHERE username=:'username' ORDER BY acctstarttime, acctuniqueid;
SQL
}
check() {
  local actual
  actual=$(snapshot)
  [[ "$actual" == "$1" ]] || { echo 'Class identity snapshot differs' >&2; exit 1; }
}
# Same user, NAS, port and Acct-Session-Id, but two independent Class values.
send "$class_a" Start 0 0 0 0
send "$class_a" Interim-Update 60 60 100 200
send "$class_a" Stop 120 120 200 400
first="$session_id|192.0.2.243|0|120|120|120|200|400"
check "$first"
send "$class_b" Start 180 0 0 0
send "$class_b" Interim-Update 240 60 700 900
second_open="$session_id|192.0.2.243|180|240|NULL|60|700|900"
check "$first"$'\n'"$second_open"
# Old-cycle replay must not touch either the old closed row or the new open one.
send "$class_a" Stop 120 120 200 400
check "$first"$'\n'"$second_open"
send "$class_b" Stop 300 120 1000 1500
second_closed="$session_id|192.0.2.243|180|300|300|120|1000|1500"
check "$first"$'\n'"$second_closed"
send "$class_b" Stop 300 120 1000 1500
check "$first"$'\n'"$second_closed"
keys=$(sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text
FROM radacct WHERE username=:'username' AND acctsessionid=:'session_id';
SQL
)
[[ "$keys" == '2|2' ]] || { echo 'Class distinct key control failed' >&2; exit 1; }
ready=1
