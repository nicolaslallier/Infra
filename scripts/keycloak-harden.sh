#!/usr/bin/env bash
# Turn on brute-force protection in every Keycloak realm. The realm-import
# files carry the same values, but `start --import-realm` skips a realm that
# already exists, so a live realm only gets them from here.
#
# Temporary lockout (60 s, growing per further failure up to 15 min) after 10
# failures within 12 h; never permanent (that would let anyone lock an admin out).
# Idempotent. A realm absent from the server (e.g. nurse, never imported) is
# skipped with a warning; a realm whose update fails is named, the others still
# run, and the exit status is non-zero.
#
# Usage: scripts/keycloak-harden.sh
set -euo pipefail
cd "$(dirname "$0")/.."

REALMS="master infra jarvis ea nurse"

[ -f .env ] || { echo "keycloak-harden.sh: .env not found (run 'make init' first)" >&2; exit 1; }
set -a
# shellcheck source=/dev/null  # .env is generated, not lintable source
source .env
set +a
: "${KEYCLOAK_ADMIN:?Set KEYCLOAK_ADMIN in .env}"
: "${KEYCLOAK_ADMIN_PASSWORD:?Set KEYCLOAK_ADMIN_PASSWORD in .env}"

kc() {
  docker exec -i keycloak-keycloak-1 /opt/keycloak/bin/kcadm.sh "$@"
}

kc config credentials --server http://localhost:8080 --realm master \
   --user "$KEYCLOAK_ADMIN" --password "$KEYCLOAK_ADMIN_PASSWORD"

failed=""
for r in $REALMS; do
  if ! got="$(kc get "realms/$r" --fields realm 2>&1)"; then
    # Only kcadm's not-found answer means "absent"; anything else (5xx,
    # connection refused, expired token) must not pass for a hardened realm.
    if grep -qiE 'Resource not found|404 Not Found' <<<"$got"; then
      echo "keycloak-harden.sh: skipped $r (absent)" >&2
    else
      echo "keycloak-harden.sh: could not read realm $r: $got" >&2
      failed="$failed $r"
    fi
    continue
  fi
  if kc update "realms/$r" -s bruteForceProtected=true -s failureFactor=10 \
       -s permanentLockout=false -s waitIncrementSeconds=60 \
       -s maxFailureWaitSeconds=900 -s maxDeltaTimeSeconds=43200; then
    echo "keycloak-harden.sh: $r hardened."
  else
    echo "keycloak-harden.sh: update of realm $r failed" >&2
    failed="$failed $r"
  fi
done
[ -z "$failed" ] || { echo "keycloak-harden.sh: failed realms:$failed" >&2; exit 1; }
