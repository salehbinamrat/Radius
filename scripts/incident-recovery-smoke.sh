#!/usr/bin/env bash
# Destructive to availability ONLY inside the disposable GitHub Actions lab.
set +x
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "${CI:-}" == true && "${GITHUB_ACTIONS:-}" == true && "${LAB_INCIDENT_FAILURE_ACK:-}" == isolated-ci ]] || {
  echo 'Isolated GitHub Actions acknowledgement required' >&2; exit 1;
}
# Require the known loopback-only lab configuration before stopping anything.
docker compose config --format json | python3 scripts/validate_lab_compose.py
set -a; source .env; set +a
umask 077
netrc=$(mktemp)
stopped=0
owned_fixture=0
recovery_user=""
cleanup() {
  local rc=$?
  trap - EXIT
  if (( stopped )); then docker compose start db >/dev/null || rc=1; fi
  if (( owned_fixture )); then
    if ! recovery_sql <<'SQL' >/dev/null
BEGIN;
DELETE FROM radacct WHERE username=:'username';
DELETE FROM radpostauth WHERE username=:'username';
DELETE FROM radcheck WHERE username=:'username';
COMMIT;
SQL
    then echo 'Recovery synthetic fixture cleanup failed' >&2; rc=1; fi
  fi
  rm -f -- "$netrc"
  exit "$rc"
}
trap cleanup EXIT
printf 'machine 127.0.0.1 login %s password %s\n' "$ADMIN_USER" "$ADMIN_PASSWORD" > "$netrc"
url=http://127.0.0.1:8080/api/service-status/incidents
read_archive() {
  curl --fail --silent --show-error --max-time 5 --netrc-file "$netrc" "$url"
}
check_archive() {
  local mode=$1 id=${2:-}
  read_archive | python3 -c '
import json,sys
x=json.load(sys.stdin)
assert x["retention"]=="volume-snapshot"
rows=[r for r in x["incidents"] if r["service"]=="postgresql"]
state=next(s["state"] for s in x["services"] if s["service"]=="postgresql")
mode,ident=sys.argv[1:]
opened=[r for r in rows if r["recoveryConfirmedAtUtc"] is None]
if mode=="healthy":
    assert state=="healthy" and not opened
elif mode=="open":
    assert state=="failed" and len(opened)==1
    print(opened[0]["id"])
elif mode=="same":
    assert len(opened)==1 and opened[0]["id"]==ident
elif mode=="closed":
    match=[r for r in rows if r["id"]==ident]
    assert state=="healthy" and not opened and len(match)==1 and match[0]["recoveryConfirmedAtUtc"]
' "$mode" "$id"
}
wait_archive() {
  local mode=$1 id=${2:-} result
  for i in $(seq 1 30); do
    if result=$(check_archive "$mode" "$id" 2>/dev/null); then printf '%s\n' "$result"; return 0; fi
    sleep 3
  done
  echo "Incident acceptance timed out: $mode" >&2
  return 1
}
# A separate synthetic identity exercises the real SQL-backed PAP and
# accounting paths, not just Status-Server. No existing account is modified.
source scripts/lab-radius-pap.sh
recovery_user="lab_$(openssl rand -hex 6)"
recovery_pass=$(openssl rand -hex 24)
session_prefix="recovery_$(openssl rand -hex 8)"
outage_class_token="0x61693a$(openssl rand -hex 16)"
[[ "$outage_class_token" =~ ^0x61693a[a-f0-9]{32}$ ]]
[[ "$recovery_user" =~ ^lab_[a-f0-9]{12}$ && "$recovery_pass" =~ ^[a-f0-9]{48}$ &&
   "$session_prefix" =~ ^recovery_[a-f0-9]{16}$ ]]
recovery_sql() {
  docker compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U radius -d radius \
    -v username="$recovery_user" -v prior="$session_prefix-prior" -v prefix="$session_prefix" -v base="${base:-0}"
}
identity() {
  local cid
  cid=$(docker compose ps -q radius)
  [[ "$cid" =~ ^[a-f0-9]{12,64}$ ]] || return 1
  docker inspect --format '{{.Id}}|{{.State.StartedAt}}|{{.RestartCount}}' "$cid"
}
wire_packet() {
  local sid="$1" stage="$2" offset="$3" duration="$4" up="$5" down="$6" class_token="${7:-}"
  [[ -z "$class_token" || "$class_token" =~ ^0x61693a[a-f0-9]{32}$ ]] || return 1
  {
    printf 'User-Name = "%s"\nAcct-Session-Id = "%s"\n' "$recovery_user" "$sid"
    if [[ -n "$class_token" ]]; then printf 'Class = %s\n' "$class_token"; fi
    printf 'NAS-IP-Address = 192.0.2.245\nNAS-Port = 9\n'
    printf 'Acct-Status-Type = %s\nEvent-Timestamp = %s\n' "$stage" "$((base+offset))"
    printf 'Acct-Session-Time = %s\nAcct-Input-Octets = %s\nAcct-Output-Octets = %s\n' "$duration" "$up" "$down"
  }
}
wire() {
  wire_packet "$@" | lab_radius_accounting
}
# Observe only during a verified intentional outage, never in normal acceptance.
db_is_stopped() {
  [[ "$(docker inspect --format '{{.State.Running}}|{{.State.Status}}' "$db_before")" == 'false|exited' ]]
}
outage_observe() {
  local outcome
  (( stopped == 1 )) && db_is_stopped || { echo 'Outage observation outside stopped database' >&2; return 1; }
  outcome=$(wire_packet "$@" | LAB_ACCOUNTING_ORDER_ACK=isolated-ci lab_radius_accounting_observe) || return 1
  db_is_stopped || return 1
  [[ "$outcome" == NO_REPLY || "$outcome" == ACK ]] || return 1
  printf 'OUTAGE_ACCOUNTING_OBSERVED stage=%s response=%s\n' "$2" "$outcome" >&2
  printf '%s\n' "$outcome"
}
outage_snapshot() {
  recovery_sql <<'SQL'
SELECT substring(acctsessionid from length(:'prefix')+2) || '|' ||
       (EXTRACT(EPOCH FROM acctstarttime)::bigint-:'base'::bigint)::text || '|' ||
       (EXTRACT(EPOCH FROM acctupdatetime)::bigint-:'base'::bigint)::text || '|' ||
       COALESCE((EXTRACT(EPOCH FROM acctstoptime)::bigint-:'base'::bigint)::text,'NULL') || '|' ||
       acctsessiontime::text || '|' || acctinputoctets::text || '|' || acctoutputoctets::text
FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid IN (:'prefix'||'-outage-interim',:'prefix'||'-outage-start',:'prefix'||'-outage-stop')
ORDER BY acctsessionid,acctuniqueid;
SQL
}
check_outage_snapshot() {
  local actual
  actual=$(outage_snapshot) || return 1
  [[ "$actual" == "$1" ]] || { echo 'OUTAGE_ACCOUNTING_SNAPSHOT_MISMATCH' >&2; return 1; }
}
# Keep this fixture distinct from the existing three outage replay sessions.
check_class_outage_snapshot() {
  local observed
  observed=$(recovery_sql <<'SQL'
SELECT (EXTRACT(EPOCH FROM acctstarttime)::bigint-:'base'::bigint)::text || '|' ||
       (EXTRACT(EPOCH FROM acctupdatetime)::bigint-:'base'::bigint)::text || '|' ||
       COALESCE((EXTRACT(EPOCH FROM acctstoptime)::bigint-:'base'::bigint)::text,'NULL') || '|' ||
       acctsessiontime::text || '|' || acctinputoctets::text || '|' || acctoutputoctets::text
FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid=:'prefix'||'-outage-class'
ORDER BY acctupdatetime, acctuniqueid;
SQL
  ) || return 1
  [[ "$observed" == "$1" ]] || { echo 'OUTAGE_CLASS_SNAPSHOT_MISMATCH' >&2; return 1; }
}
wait_archive healthy >/dev/null
[[ "$(recovery_sql <<'SQL'
SELECT (SELECT count(*) FROM radcheck WHERE username=:'username')
     + (SELECT count(*) FROM radacct WHERE username=:'username')
     + (SELECT count(*) FROM radpostauth WHERE username=:'username')
     + (SELECT count(*) FROM app_lab_accounts WHERE username=:'username');
SQL
)" == 0 ]] || { echo 'Recovery identity already in use' >&2; exit 1; }
# Synthetic random password travels over stdin, never an external argv.
printf "INSERT INTO radcheck(username,attribute,op,value) VALUES (:'username','Cleartext-Password',':=','%s');\n" "$recovery_pass" |
  recovery_sql >/dev/null 2>&1 || { echo 'Recovery synthetic credential insert failed' >&2; exit 1; }
owned_fixture=1
radius_before=$(identity)
base=$(($(date +%s)-900))
lab_radius_pap "$recovery_user" "$recovery_pass" Access-Accept
lab_radius_pap "$recovery_user" INVALID_PASSWORD Access-Reject
wire "$session_prefix-prior" Start 0 0 0 0
wire "$session_prefix-prior" Interim-Update 60 60 100 200
[[ "$(recovery_sql <<'SQL'
SELECT count(*)::text || '|' || count(*) FILTER (
  WHERE acctsessionid=:'prior' AND acctstoptime IS NULL
  AND acctinputoctets=100 AND acctoutputoctets=200 AND acctsessiontime=60)::text
FROM radacct WHERE username=:'username';
SQL
)" == '1|1' ]] || { echo 'Pre-outage accounting fixture differs' >&2; exit 1; }
echo 'RADIUS_SQL_PRE_OUTAGE_PASS pap=2 open_sessions=1'
# Two open sessions and one not yet started; all identities are synthetic.
for suffix in outage-interim outage-stop; do
  wire "$session_prefix-$suffix" Start 10 0 0 0
  wire "$session_prefix-$suffix" Interim-Update 40 30 10 20
done
outage_before=$'outage-interim|10|40|NULL|30|10|20\noutage-stop|10|40|NULL|30|10|20'
check_outage_snapshot "$outage_before"
wire "$session_prefix-outage-class" Start 360 0 0 0 "$outage_class_token"
wire "$session_prefix-outage-class" Interim-Update 420 60 100 200 "$outage_class_token"
class_open='360|420|NULL|60|100|200'
class_closed='360|540|540|180|300|600'
check_class_outage_snapshot "$class_open"
db_before=$(docker compose ps -q db)
[[ "$db_before" =~ ^[a-f0-9]{12,64}$ ]]
stopped=1
docker compose stop db >/dev/null
incident=$(wait_archive open)
[[ -n "$incident" ]]
# Keep PostgreSQL stopped; verify persisted identity through an API process restart.
# Send exactly once while PostgreSQL is stopped. ACK is adverse evidence.
outage_start=$(outage_observe "$session_prefix-outage-start" Start 70 0 0 0)
outage_interim=$(outage_observe "$session_prefix-outage-interim" Interim-Update 80 70 100 200)
outage_stop=$(outage_observe "$session_prefix-outage-stop" Stop 90 80 300 600)
# Simulate a NAS that omits Class from Stop during the same verified outage.
class_stop=$(outage_observe "$session_prefix-outage-class" Stop 540 180 300 600)
docker compose restart api >/dev/null
wait_archive same "$incident" >/dev/null
docker compose start db >/dev/null
for i in $(seq 1 30); do
  if curl --fail --silent --max-time 3 http://127.0.0.1:8080/api/health/ready >/dev/null; then break; fi
  if (( i == 30 )); then echo 'PostgreSQL recovery readiness failed' >&2; exit 1; fi
  sleep 3
done
wait_archive closed "$incident" >/dev/null
stopped=0
echo 'Isolated PostgreSQL confirmed incident, stable identity after API restart, and confirmed recovery PASS'

# First prove recovery WITHOUT a daemon/container restart. No retry of a
# failed wire packet is allowed to conceal a lost response. The readiness
# archive above is a bounded prerequisite, not evidence of RADIUS SQL recovery.
[[ "$(identity)" == "$radius_before" ]] || { echo 'RADIUS restarted during outage' >&2; exit 1; }
lab_radius_pap "$recovery_user" "$recovery_pass" Access-Accept || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL PAP acceptance' >&2; exit 1; }
lab_radius_pap "$recovery_user" INVALID_PASSWORD Access-Reject || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL PAP rejection' >&2; exit 1; }
wire "$session_prefix-prior" Interim-Update 120 120 200 400 || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL existing session update' >&2; exit 1; }
wire "$session_prefix-prior" Stop 180 180 300 600 || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL existing session stop' >&2; exit 1; }
# Check durable state BEFORE the simulated NAS replay.
check_outage_snapshot "$outage_before"
[[ "$outage_start/$outage_interim/$outage_stop" == NO_REPLY/NO_REPLY/NO_REPLY ]] || {
  echo 'OUTAGE_ACCOUNTING_UNSAFE_ACK: response without durable accounting' >&2; exit 1;
}
echo 'OUTAGE_ACCOUNTING_NO_FALSE_ACK_PASS packets=3 prior_snapshot_preserved=true'
# Replay the previously missing Start from two independently dispatched lab
# clients before any sequential replay can create the row. Require both replies.
wire "$session_prefix-outage-start" Start 70 0 0 0 &
first_start=$!
wire "$session_prefix-outage-start" Start 70 0 0 0 &
second_start=$!
start_failed=0
for start_pid in "$first_start" "$second_start"; do
  if ! wait "$start_pid"; then start_failed=1; fi
done
(( start_failed == 0 )) || { echo 'OUTAGE_ACCOUNTING_CONCURRENT_START_NO_REPLY' >&2; exit 1; }
check_outage_snapshot $'outage-interim|10|40|NULL|30|10|20\noutage-start|70|70|NULL|0|0|0\noutage-stop|10|40|NULL|30|10|20'
echo 'OUTAGE_ACCOUNTING_CONCURRENT_START_PASS replies=2 exact_snapshot=true'

# Dispatch a valid Stop and an older Interim for the same recovered session
# before any sequential Stop replay. Neither packet may be lost and the final
# logical row must be closed with the Stop's values regardless of arrival order.
wire "$session_prefix-outage-stop" Stop 90 80 300 600 &
stop_replay=$!
wire "$session_prefix-outage-stop" Interim-Update 20 10 4 8 &
stale_interim=$!
settle_failed=0
for settle_pid in "$stop_replay" "$stale_interim"; do
  if ! wait "$settle_pid"; then settle_failed=1; fi
done
(( settle_failed == 0 )) || { echo 'OUTAGE_ACCOUNTING_CONCURRENT_SETTLE_NO_REPLY' >&2; exit 1; }
check_outage_snapshot $'outage-interim|10|40|NULL|30|10|20\noutage-start|70|70|NULL|0|0|0\noutage-stop|10|90|90|80|300|600'
echo 'OUTAGE_ACCOUNTING_CONCURRENT_SETTLE_PASS replies=2 closed_snapshot_exact=true'

# Simulate explicit NAS retransmission; not automatic server buffering.
for replay in 1 2; do
  wire "$session_prefix-outage-start" Start 70 0 0 0
  wire "$session_prefix-outage-interim" Interim-Update 80 70 100 200
  wire "$session_prefix-outage-stop" Stop 90 80 300 600
  check_outage_snapshot $'outage-interim|10|80|NULL|70|100|200\noutage-start|70|70|NULL|0|0|0\noutage-stop|10|90|90|80|300|600'
done
wire "$session_prefix-outage-interim" Stop 100 90 150 300
wire "$session_prefix-outage-start" Stop 130 60 50 100
wire "$session_prefix-outage-stop" Interim-Update 40 30 10 20
check_outage_snapshot $'outage-interim|10|100|100|90|150|300\noutage-start|70|130|130|60|50|100\noutage-stop|10|90|90|80|300|600'
outage_totals=$(recovery_sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text || '|' ||
       sum(acctinputoctets)::text || '|' || sum(acctoutputoctets)::text
FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid IN (:'prefix'||'-outage-interim',:'prefix'||'-outage-start',:'prefix'||'-outage-stop');
SQL
)
[[ "$outage_totals" == '3|3|500|1000' ]] || { echo 'OUTAGE_ACCOUNTING_REPLAY_TOTALS_FAIL' >&2; exit 1; }
[[ "$(identity)" == "$radius_before" ]] || { echo 'RADIUS restarted during outage replay' >&2; exit 1; }
# Remove only verified extra rows; preserve the original nine-session gate.
recovery_sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid IN (:'prefix'||'-outage-interim',:'prefix'||'-outage-start',:'prefix'||'-outage-stop');
SQL
check_outage_snapshot ''
echo 'OUTAGE_ACCOUNTING_REPLAY_PASS packets=3 replays=6 closed_sessions=3 exact_counters=true nas_replay_simulated=true server_buffering_verified=false billing_ready=false'

# Characterize Class loss after recovery, not a reconciliation or billing policy.
[[ "$class_stop" == NO_REPLY ]] || { echo 'OUTAGE_CLASS_UNSAFE_ACK' >&2; exit 1; }
check_class_outage_snapshot "$class_open"
wire "$session_prefix-outage-class" Stop 540 180 300 600
check_class_outage_snapshot "$class_open"$'\n'"$class_closed"
wire "$session_prefix-outage-class" Stop 540 180 300 600 "$outage_class_token"
check_class_outage_snapshot "$class_closed"$'\n'"$class_closed"
outage_class_totals=$(recovery_sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text || '|' ||
       sum(acctinputoctets)::text || '|' || sum(acctoutputoctets)::text
FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid=:'prefix'||'-outage-class';
SQL
)
[[ "$outage_class_totals" == '2|2|600|1200' ]] || { echo 'OUTAGE_CLASS_TOTALS_MISMATCH' >&2; exit 1; }
[[ "$(identity)" == "$radius_before" ]] || { echo 'RADIUS restarted during Class recovery' >&2; exit 1; }
recovery_sql <<'SQL' >/dev/null
DELETE FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet
 AND acctsessionid=:'prefix'||'-outage-class';
SQL
check_class_outage_snapshot ""
echo 'OUTAGE_CLASS_LOSS_CHARACTERIZED rows=2 keys=2 double_count_risk=true billing_ready=false'

# Four independent workers, two complete sessions per worker. Exact SQL
# snapshots below detect missing writes, duplicate rows, or lost updates.
recovery_worker() {
  local worker="$1" j sid
  for j in 1 2; do
    sid="$session_prefix-$worker-$j"
    lab_radius_pap "$recovery_user" "$recovery_pass" Access-Accept ||
      { printf 'RECOVERY_WORKER_FAILED worker=%s cycle=%s stage=PAP\n' "$worker" "$j" >&2; return 1; }
    wire "$sid" Start 240 0 0 0 ||
      { printf 'RECOVERY_WORKER_FAILED worker=%s cycle=%s stage=Start\n' "$worker" "$j" >&2; return 1; }
    wire "$sid" Interim-Update 300 60 100 200 ||
      { printf 'RECOVERY_WORKER_FAILED worker=%s cycle=%s stage=Interim\n' "$worker" "$j" >&2; return 1; }
    wire "$sid" Stop 360 120 200 400 ||
      { printf 'RECOVERY_WORKER_FAILED worker=%s cycle=%s stage=Stop\n' "$worker" "$j" >&2; return 1; }
  done
}
pids=()
for worker in 1 2 3 4; do
  recovery_worker "$worker" &
  pids+=("$!")
done
worker_failed=0
for pid in "${pids[@]}"; do
  if ! wait "$pid"; then worker_failed=1; fi
done
(( worker_failed == 0 )) || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL concurrent wire request' >&2; exit 1; }
[[ "$(identity)" == "$radius_before" ]] || { echo 'RADIUS restarted during recovery probe' >&2; exit 1; }
result=$(recovery_sql <<'SQL'
SELECT count(*)::text || '|' || count(DISTINCT acctuniqueid)::text || '|' ||
 count(*) FILTER (WHERE acctsessionid=:'prior' AND acctstoptime IS NOT NULL
  AND acctinputoctets=300 AND acctoutputoctets=600 AND acctsessiontime=180)::text || '|' ||
 count(*) FILTER (WHERE acctsessionid IN (
    SELECT :'prefix'||'-'||w||'-'||j FROM generate_series(1,4) w CROSS JOIN generate_series(1,2) j
  ) AND acctstoptime IS NOT NULL
  AND acctinputoctets=200 AND acctoutputoctets=400 AND acctsessiontime=120)::text || '|' ||
 sum(acctinputoctets)::text || '|' || sum(acctoutputoctets)::text
FROM radacct WHERE username=:'username' AND nasipaddress='192.0.2.245'::inet;
SQL
)
[[ "$result" == '9|9|1|8|1900|3800' ]] || { echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_FAIL stored counters or scope differ' >&2; exit 1; }
[[ "$(recovery_sql <<'SQL'
SELECT count(*) FROM radacct WHERE username=:'username';
SQL
)" == 9 ]] || { echo 'Recovery session count differs' >&2; exit 1; }
echo 'RADIUS_SQL_AUTOMATIC_RECOVERY_PASS same_container=true workers=4 closed_sessions=9 pap_after=10 exact_counters=true all_pool_sockets_proven=false'


# This test deliberately kills PostgreSQL connections. API readiness does not
# prove every FreeRADIUS SQL pool socket has recovered. Run 47088626015
# recorded SQLSTATE 57P01 and a later valid accounting request with NO_REPLY.
# After the independent strict automatic-recovery gate, reinitialize the
# RADIUS pool in this disposable CI stack before unrelated
# strict accounting tests. This is explicit coordinated lab recovery, NOT
# evidence of automatic RADIUS recovery and NOT a production restart policy.
docker compose restart radius >/dev/null
for i in $(seq 1 20); do
  if docker compose exec -T radius /usr/local/bin/radius-health-probe.sh; then
    echo 'RADIUS authenticated transport ready after coordinated lab restart'
    break
  fi
  if (( i == 20 )); then
    echo 'RADIUS coordinated lab recovery failed' >&2
    exit 1
  fi
  sleep 2
done
# The subsequent mandatory PAP and wire accounting gates still require real
# authenticated responses and stored rows; never convert NO_REPLY to success.
echo 'LAB_COORDINATED_RADIUS_RECOVERY transport_ready=true automatic_sql_recovery_verified=false'
