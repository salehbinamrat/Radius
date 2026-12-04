#!/usr/bin/env bash
# Shared lab PAP/accounting transport: no secrets in external argv or raw packet logs.
# Source from local smoke scripts; not an installed runtime component.
lab_radius_pap() {
  local name="$1" password="$2" expected="$3" rate="${4:-}"
  [[ "$name" =~ ^lab_[a-f0-9]{12}$ && "$password" =~ ^[a-zA-Z0-9_]{1,64}$ ]] || return 1
  [[ "$expected" == Access-Accept || "$expected" == Access-Reject ]] || return 1
  [[ -z "$rate" || ( "$expected" == Access-Accept && "$rate" =~ ^[0-9]+k/[0-9]+k$ ) ]] || return 1
  {
    printf 'User-Name = "%s"\nUser-Password = "%s"\n' "$name" "$password"
    printf 'NAS-IP-Address = 10.255.70.21\nNAS-Port = 0\nMessage-Authenticator = 0x00\n'
  } | lab_radius_exchange auth "$expected" "$rate"
}

# Accounting callers supply their existing synthetic packet on stdin.
lab_radius_accounting() {
  lab_radius_exchange acct Accounting-Response ""
}

# Only characterization of replayed packets may observe a missing response.
# A missing response is adverse evidence, not successful accounting.
lab_radius_accounting_observe() {
  [[ "${CI:-}" == true && "${LAB_ACCOUNTING_ORDER_ACK:-}" == isolated-ci ]] || return 1
  lab_radius_exchange acct Accounting-Response "" observe
}

lab_radius_exchange() {
  local mode="$1" expected="$2" rate="$3" observation="${4:-strict}"
  [[ "$observation" == strict || ( "$observation" == observe && "$mode/$expected" == acct/Accounting-Response ) ]] || return 1
  case "$mode/$expected" in
    auth/Access-Accept|auth/Access-Reject|acct/Accounting-Response) ;;
    *) return 1 ;;
  esac
  [[ -z "$rate" || ( "$mode/$expected" == auth/Access-Accept && "$rate" =~ ^[0-9]+k/[0-9]+k$ ) ]] || return 1
  local result rc=0
  # Only fixed diagnostic tokens may cross the container boundary. Never
  # forward radclient output (which may contain credentials) or Docker stderr.
  result=$(
    # Stage the complete request before starting Docker. A finite regular
    # file avoids racing a live producer through concurrent exec streams.
    # Byte counts are nonsecret; never put packet data or a digest in argv.
    set +x
    umask 077
    packet_file=$(mktemp) || { printf 'REQUEST_FILE_FAILED\n'; exit 1; }
    trap 'rm -f -- "$packet_file"' EXIT
    cat >"$packet_file" || { printf 'REQUEST_READ_FAILED\n'; exit 1; }
    bytes=$(wc -c <"$packet_file") || { printf 'REQUEST_READ_FAILED\n'; exit 1; }
    read -r bytes <<<"$bytes"
    [[ "$bytes" =~ ^[0-9]+$ && "$bytes" -gt 0 ]] || { printf 'REQUEST_EMPTY\n'; exit 1; }
    docker compose exec -T radius bash -c '
    set +x
    set -euo pipefail
    umask 077
    fail() { printf "%s\n" "$1"; exit 1; }
    secret_file=$(mktemp) || fail SECRET_FILE_FAILED
    trap "rm -f -- \"\$secret_file\" \"\${error_file:-}\" \"\${request_file:-}\"" EXIT
    error_file=$(mktemp) || fail SECRET_FILE_FAILED
    request_file=$(mktemp) || fail REQUEST_FILE_FAILED
    # Read to EOF before invoking radclient. It can exit zero with no
    # packets, which is not evidence of an authenticated response.
    timeout 5s cat >"$request_file" || fail REQUEST_READ_FAILED
    actual=$(wc -c <"$request_file") || fail REQUEST_READ_FAILED
    read -r actual <<<"$actual"
    [[ "$5" =~ ^[0-9]+$ && "$5" -gt 0 && "$actual" == "$5" ]] || fail REQUEST_LENGTH_MISMATCH
    bash /opt/radius/radius_secret_input.sh RADIUS_SECRET >"$secret_file" || fail SECRET_READ_FAILED
    case "$3" in
      auth) port=1812 ;;
      acct) port=1813 ;;
      *) exit 1 ;;
    esac
    rc=0
    summary=()
    if [[ "$3" == acct ]]; then summary=(-s); fi
    # Header/summary checks use stdout only; a diagnostic on stderr cannot
    # create a valid packet header or interleave with one.
    reply=$(LC_ALL=C timeout 5s radclient -x -r 1 -t 3 -S "$secret_file" "${summary[@]}" "127.0.0.1:$port" "$3" <"$request_file" 2>"$error_file") || rc=$?
    diagnostics=$(cat "$error_file") || fail CLIENT_FAILED
    combined=$(printf "%s\n%s" "$reply" "$diagnostics")
    if grep -Eiq "verification failed|decode failed|invalid (response )?authenticator|Received bad packet|Received reply to request we did not send" <<<"$combined"; then
      fail RESPONSE_VERIFICATION_FAILED
    fi
    # The pinned radclient returns 1 and emits this diagnostic when its
    # own reply deadline expires. Never classify an outer timeout, a
    # verification/decode error, or a received unexpected packet as no reply.
    if [[ "$4" == observe && "$rc" == 1 ]] &&
       grep -Eq "(^|[[:space:]])No reply from server for ID [0-9]+ socket [0-9]+$" <<<"$combined" &&
       ! grep -Eiq "Received " <<<"$combined"; then
      printf "NO_REPLY\n"
      exit 0
    fi
    if [[ "$rc" == 124 || "$rc" == 137 ]]; then fail CLIENT_TIMEOUT; fi
    if [[ "$rc" == 1 ]] &&
       grep -Eq "(^|[[:space:]])No reply from server for ID [0-9]+ socket [0-9]+$" <<<"$combined" &&
       ! grep -Eiq "Received " <<<"$combined"; then
      fail NO_REPLY
    fi
    if [[ "$1" != Access-Reject ]]; then
      [[ "$rc" == 0 ]] || fail CLIENT_FAILED
    else
      [[ "$rc" == 0 || "$rc" == 1 ]] || fail CLIENT_FAILED
    fi
    # Require a single actual received response, not the client diagnostic
    # "Expected Access-Accept got Access-Reject".
    count=$(grep -Ec "^Received (Access-(Accept|Reject|Challenge)|Accounting-Response)([[:space:]]|$)" <<<"$reply") || true
    if [[ "$count" == 0 && "$3" == acct && "$rc" == 0 ]]; then
      # The client reports zero for every counter when no request was sent.
      # Distinguish that condition without accepting any missing header.
      zero_summary=1
      for field in Accepted Rejected Lost "Passed filter" "Failed filter"; do
        if [[ $(grep -Ec "^[[:space:]]*$field[[:space:]]*:" <<<"$reply") != 1 ]] ||
           ! grep -Eq "^[[:space:]]*$field[[:space:]]*:[[:space:]]*0[[:space:]]*$" <<<"$reply"; then
          zero_summary=0
        fi
      done
      if (( zero_summary )); then fail CLIENT_NO_REQUEST; fi
    fi
    [[ "$count" != 0 ]] || fail RESPONSE_HEADER_MISSING
    [[ "$count" == 1 ]] || fail RESPONSE_HEADER_MULTIPLE
    grep -Eq "^Received $1([[:space:]]|$)" <<<"$reply" || fail RESPONSE_TYPE_INVALID
    if [[ "$3" == acct ]]; then
      for field in Accepted Rejected Lost "Passed filter" "Failed filter"; do
        expected_count=0
        if [[ "$field" == Accepted || "$field" == "Passed filter" ]]; then expected_count=1; fi
        [[ $(grep -Ec "^[[:space:]]*$field[[:space:]]*:" <<<"$reply") == 1 ]] || fail ACCOUNTING_SUMMARY_INVALID
        grep -Eq "^[[:space:]]*$field[[:space:]]*:[[:space:]]*$expected_count[[:space:]]*$" <<<"$reply" || fail ACCOUNTING_SUMMARY_INVALID
      done
    fi
    if [[ -n "$2" ]]; then
      grep -Eq "^[[:space:]]*Mikrotik-Rate-Limit[[:space:]]*=[[:space:]]*\"?$2\"?[[:space:]]*$" <<<"$reply" || fail RATE_LIMIT_INVALID
    fi
    if [[ "$4" == observe ]]; then printf "ACK\n"; fi
    ' bash "$expected" "$rate" "$mode" "$observation" "$bytes" <"$packet_file" 2>/dev/null
  ) || rc=$?
  if [[ "$rc" != 0 ]]; then
    case "$result" in
      REQUEST_FILE_FAILED|REQUEST_READ_FAILED|REQUEST_EMPTY|REQUEST_LENGTH_MISMATCH|CLIENT_NO_REQUEST|SECRET_FILE_FAILED|SECRET_READ_FAILED|CLIENT_TIMEOUT|RESPONSE_VERIFICATION_FAILED|NO_REPLY|CLIENT_FAILED|RESPONSE_HEADER_MISSING|RESPONSE_HEADER_MULTIPLE|ACCOUNTING_SUMMARY_INVALID|RESPONSE_TYPE_INVALID|RATE_LIMIT_INVALID) ;;
      *) result=CONTAINER_OR_TRANSPORT_FAILED ;;
    esac
    printf 'LAB_RADIUS_EXCHANGE_FAILED mode=%s reason=%s\n' "$mode" "$result" >&2
    return 1
  fi
  if [[ "$observation" == observe && ( "$result" == ACK || "$result" == NO_REPLY ) ]]; then
    printf '%s\n' "$result"
  elif [[ "$observation" == strict && -z "$result" ]]; then
    return 0
  else
    printf 'LAB_RADIUS_EXCHANGE_FAILED mode=%s reason=UNEXPECTED_TRANSPORT_OUTPUT\n' "$mode" >&2
    return 1
  fi
}
