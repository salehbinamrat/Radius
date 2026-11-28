#!/usr/bin/env bash
set +x
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ ! -f .env ]]; then echo 'Run scripts/setup.sh first'; exit 1; fi
set -a; source .env; set +a
: "${RADIUS_SECRET:?}"
source scripts/lab-radius-pap.sh
# Laboratory account only; never run this against a live production DB.
umask 077
USER_NAME="lab_$(openssl rand -hex 6)"
USER_PASS="$(openssl rand -hex 12)"
[[ "$USER_NAME" =~ ^lab_[a-f0-9]{12}$ && "$USER_PASS" =~ ^[a-f0-9]{24}$ ]]
cleanup() {
  local status=$?
  trap - EXIT
  # Remove only this generated credential, not every row with the same name.
  # Both interpolated values are validated hexadecimal fixture data.
  if ! printf "DELETE FROM radcheck WHERE username='%s' AND attribute='Cleartext-Password' AND op=':=' AND value='%s';\n" "$USER_NAME" "$USER_PASS" |
       docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius >/dev/null 2>&1; then
    echo 'Laboratory credential cleanup failed; inspect the disposable database' >&2
    status=1
  fi
  exit "$status"
}
trap cleanup EXIT
if ! printf "INSERT INTO radcheck (username,attribute,op,value) VALUES ('%s','Cleartext-Password',':=','%s');\n" "$USER_NAME" "$USER_PASS" |
     docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U radius -d radius >/dev/null 2>&1; then
  echo 'Laboratory credential setup failed' >&2
  exit 1
fi
echo 'Testing PAP authentication against the local RADIUS container...'
lab_radius_pap "$USER_NAME" "$USER_PASS" Access-Accept || { echo 'Laboratory PAP acceptance failed' >&2; exit 1; }
echo 'Testing negative authentication (wrong password)...'
lab_radius_pap "$USER_NAME" INVALID_PASSWORD Access-Reject || { echo 'Laboratory PAP rejection failed' >&2; exit 1; }
echo 'Authentication smoke tests passed.'
