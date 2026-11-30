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

lab_radius_exchange() {
  local mode="$1" expected="$2" rate="$3"
  case "$mode/$expected" in
    auth/Access-Accept|auth/Access-Reject|acct/Accounting-Response) ;;
    *) return 1 ;;
  esac
  [[ -z "$rate" || ( "$mode/$expected" == auth/Access-Accept && "$rate" =~ ^[0-9]+k/[0-9]+k$ ) ]] || return 1
  docker compose exec -T radius bash -c '
    set +x
    set -euo pipefail
    umask 077
    secret_file=$(mktemp)
    trap "rm -f -- \"\$secret_file\"" EXIT
    bash /opt/radius/radius_secret_input.sh RADIUS_SECRET >"$secret_file"
    case "$3" in
      auth) port=1812 ;;
      acct) port=1813 ;;
      *) exit 1 ;;
    esac
    rc=0
    reply=$(timeout 5s radclient -x -r 1 -t 3 -S "$secret_file" "127.0.0.1:$port" "$3" 2>&1) || rc=$?
    if [[ "$1" != Access-Reject ]]; then
      [[ "$rc" == 0 ]] || exit 1
    else
      [[ "$rc" == 0 || "$rc" == 1 ]] || exit 1
    fi
    # Require a single actual received response, not the client diagnostic
    # "Expected Access-Accept got Access-Reject".
    [[ $(grep -Ec "^Received (Access-(Accept|Reject|Challenge)|Accounting-Response)([[:space:]]|$)" <<<"$reply") == 1 ]]
    grep -Eq "^Received $1([[:space:]]|$)" <<<"$reply"
    if [[ -n "$2" ]]; then
      grep -Eq "^[[:space:]]*Mikrotik-Rate-Limit[[:space:]]*=[[:space:]]*\"?$2\"?[[:space:]]*$" <<<"$reply"
    fi
  ' bash "$expected" "$rate" "$mode" >/dev/null 2>&1
}
