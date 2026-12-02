#!/usr/bin/env bash
# Synthetic SQL fixtures and real RADIUS Accounting-On/Off on dedicated TEST-NET addresses.
set +x
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
[[ "${CI:-}" == true && "${LAB_ACCOUNTING_RELOAD_ACK:-}" == isolated-ci ]] || {
  echo 'Refusing NAS reload probe outside disposable CI' >&2; exit 2;
}
[[ -f .env ]]
set -a; source .env; set +a
: "${RADIUS_SECRET:?}"
source scripts/lab-radius-pap.sh
username="lab_$(openssl rand -hex 6)"
[[ "$username" =~ ^lab_[a-f0-9]{12}$ ]]
base=$(($(date +%s)-900))
[[ "$base" -gt 0 && "$base" -lt 4294966995 ]]
sql() {
  docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
    -v username="$username" -v base="$base"
}
# Never send a NAS-wide update to a pre-existing fixture or other NAS.
unused=$(sql <<'SQL'
SELECT count(*) FROM radacct WHERE nasipaddress IN ('192.0.2.241'::inet, '192.0.2.242'::inet)
 OR username=:'username';
SQL
)
[[ "$unused" == 0 ]] || { echo 'Dedicated NAS fixture addresses already in use' >&2; exit 1; }
ready=0
cleanup() {
  local rc=$?
  trap - EXIT
  if ! sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND nasipaddress IN ('192.0.2.241'::inet, '192.0.2.242'::inet);
SQL
  then
    echo 'NAS reload fixture cleanup failed' >&2
    rc=1
  fi
  # An SQL command exit code alone is not proof that all fixtures vanished.
  local remaining
  if ! remaining=$(sql <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username';
SQL
  ) || [[ "$remaining" != 0 ]]; then
    echo 'NAS reload fixture cleanup verification failed' >&2
    rc=1
  fi
  if [[ "$rc" == 0 && "$ready" == 1 ]]; then
    echo 'NAS_RELOAD_MONOTONIC_ACCEPTANCE_PASS events=2 rows=5 billing_ready=false'
  fi
  exit "$rc"
}
trap cleanup EXIT
sql <<'SQL' >/dev/null
INSERT INTO radacct
 (acctsessionid, acctuniqueid, username, nasipaddress, acctstarttime, acctupdatetime,
  acctstoptime, acctsessiontime, acctinputoctets, acctoutputoctets)
SELECT id, md5(:'username' || '-' || id), :'username', nas::inet,
 to_timestamp(:'base'::bigint + started), to_timestamp(:'base'::bigint + updated),
 CASE WHEN stopped IS NULL THEN NULL ELSE to_timestamp(:'base'::bigint + stopped) END,
 duration, up, down
FROM (VALUES
 ('a-old', '192.0.2.241',0,60,NULL::integer,60,100,200),
 ('b-newer-update', '192.0.2.241',0,200,NULL,200,300,400),
 ('c-newer-start', '192.0.2.241',180,200,NULL,20,500,600),
 ('d-other-nas', '192.0.2.242',0,60,NULL,60,700,800),
 ('e-duration', '192.0.2.241',0,60,NULL,180,900,1000)
) AS fixture(id,nas,started,updated,stopped,duration,up,down);
SQL
snapshot() {
  sql <<'SQL'
SELECT acctsessionid || '|' || host(nasipaddress) ||
 '|' || (EXTRACT(EPOCH FROM acctstarttime)::bigint - :'base'::bigint)::text ||
 '|' || (EXTRACT(EPOCH FROM acctupdatetime)::bigint - :'base'::bigint)::text ||
 '|' || COALESCE((EXTRACT(EPOCH FROM acctstoptime)::bigint - :'base'::bigint)::text,'NULL') ||
 '|' || acctsessiontime::text || '|' || acctinputoctets::text || '|' || acctoutputoctets::text
FROM radacct WHERE username=:'username' ORDER BY acctsessionid;
SQL
}
check() {
  local actual
  actual=$(snapshot)
  [[ "$actual" == "$1" ]] || { echo 'NAS reload snapshot differs from expected monotonic state' >&2; exit 1; }
}
event() {
  printf 'NAS-IP-Address = 192.0.2.241\nAcct-Status-Type = %s\nEvent-Timestamp = %s\n' "$1" "$((base+$2))" |
    lab_radius_accounting || { echo "NAS reload transport failed: $1 offset=$2" >&2; exit 1; }
}
check 'a-old|192.0.2.241|0|60|NULL|60|100|200
b-newer-update|192.0.2.241|0|200|NULL|200|300|400
c-newer-start|192.0.2.241|180|200|NULL|20|500|600
d-other-nas|192.0.2.242|0|60|NULL|60|700|800
e-duration|192.0.2.241|0|60|NULL|180|900|1000'
# Delayed Accounting-On closes only the eligible old row; other NAS,
# newer start/update and higher cumulative duration remain untouched.
event Accounting-On 150
check 'a-old|192.0.2.241|0|150|150|150|100|200
b-newer-update|192.0.2.241|0|200|NULL|200|300|400
c-newer-start|192.0.2.241|180|200|NULL|20|500|600
d-other-nas|192.0.2.242|0|60|NULL|60|700|800
e-duration|192.0.2.241|0|60|NULL|180|900|1000'
# Accounting-Off aliases the same query: a later valid event closes the
# three remaining target rows, preserving bytes and the previous closure.
event Accounting-Off 300
check 'a-old|192.0.2.241|0|150|150|150|100|200
b-newer-update|192.0.2.241|0|300|300|300|300|400
c-newer-start|192.0.2.241|180|300|300|120|500|600
d-other-nas|192.0.2.242|0|60|NULL|60|700|800
e-duration|192.0.2.241|0|300|300|300|900|1000'
ready=1
