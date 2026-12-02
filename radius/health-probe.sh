#!/usr/bin/env bash
# A Status-Server packet checks the local RADIUS engine, not subscriber access.
# No external destinations, no credentials on argv, no packet dumps to logs.
set +x
set -euo pipefail
export LC_ALL=C
fail_probe() {
  printf 'RADIUS_STATUS_PROBE_FAILED reason=%s\n' "$1" >&2
  return 1
}
verify_status_reply() {
  local rc="$1" reply="$2" diagnostics="$3" count combined
  combined=$(printf '%s\n%s' "$reply" "$diagnostics")
  if grep -Eiq 'verification failed|decode failed|invalid (response )?authenticator|Received bad packet|Received reply to request we did not send' <<<"$combined"; then
    fail_probe RESPONSE_VERIFICATION_FAILED; return 1
  fi
  if [[ "$rc" == 124 || "$rc" == 137 ]]; then
    fail_probe CLIENT_TIMEOUT; return 1
  fi
  if [[ "$rc" != 0 ]]; then
    if [[ "$rc" == 1 ]] &&
       grep -Eq '(^|[[:space:]])No reply from server for ID [0-9]+ socket [0-9]+$' <<<"$combined" &&
       ! grep -Eiq 'Received ' <<<"$combined"; then
      fail_probe NO_REPLY; return 1
    fi
    fail_probe CLIENT_FAILED; return 1
  fi
  count=$(grep -Ec '^Received (Access-(Accept|Reject|Challenge)|Accounting-Response)([[:space:]]|$)' <<<"$reply") || true
  [[ "$count" != 0 ]] || { fail_probe RESPONSE_HEADER_MISSING; return 1; }
  [[ "$count" == 1 ]] || { fail_probe RESPONSE_HEADER_MULTIPLE; return 1; }
  grep -Eq '^Received Access-Accept([[:space:]]|$)' <<<"$reply" ||
    { fail_probe RESPONSE_TYPE_INVALID; return 1; }
}
main() {
  umask 077
  local reply diagnostics rc=0
  secret_file=$(mktemp) || { fail_probe SECRET_FILE_FAILED; return 1; }
  trap 'rm -f -- "$secret_file" "${error_file:-}"' EXIT
  error_file=$(mktemp) || { fail_probe SECRET_FILE_FAILED; return 1; }
  bash /opt/radius/radius_secret_input.sh RADIUS_SECRET >"$secret_file" 2>/dev/null ||
    { fail_probe SECRET_READ_FAILED; return 1; }
  # Keep the original deadline and single-attempt policy. A line on stderr
  # is never a verified packet header; raw client output stays private.
  reply=$(printf 'Message-Authenticator = 0x00\n' |
    timeout 4s radclient -x -r 1 -t 2 -S "$secret_file" 127.0.0.1:1812 status 2>"$error_file") || rc=$?
  diagnostics=$(cat "$error_file") || { fail_probe CLIENT_FAILED; return 1; }
  verify_status_reply "$rc" "$reply" "$diagnostics"
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main
fi
