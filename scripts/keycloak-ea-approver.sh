#!/usr/bin/env bash
# Create the realm role `ea-approver` in realm `ea` if it is missing, and grant
# it to one user. keycloak/realm-import/ea-realm.json declares the role, but
# `start --import-realm` skips a realm that already exists, so the live realm
# only gets it from here.
#
# `ea-approver` approves, rejects, locks EA elements and publishes packages
# (EA docs/adr/0048). It must NOT imply `ea-editor`: the role is created plain
# and this script refuses to go on if it finds it composite.
#
# Idempotent: re-running changes nothing. Without a user, it lists the humans
# holding `ea-editor` and exits 1.
#
# Usage: scripts/keycloak-ea-approver.sh <username>
set -euo pipefail
cd "$(dirname "$0")/.."

REALM=ea
ROLE=ea-approver
user="${1:-}"

die() { echo "keycloak-ea-approver.sh: $*" >&2; exit 1; }

[ -f .env ] || die ".env not found (run 'make init' first)"
set -a
# shellcheck source=/dev/null  # .env is generated, not lintable source
source .env
set +a
: "${KEYCLOAK_ADMIN:?Set KEYCLOAK_ADMIN in .env}"
: "${KEYCLOAK_ADMIN_PASSWORD:?Set KEYCLOAK_ADMIN_PASSWORD in .env}"

# Keycloak runs on the Mac mini: run this on the mini, or with DOCKER_HOST /
# DOCKER_CONTEXT pointed at its Colima daemon.
kc() {
  docker exec -i keycloak-keycloak-1 /opt/keycloak/bin/kcadm.sh "$@"
}

kc config credentials --server http://localhost:8080 --realm master \
   --user "$KEYCLOAK_ADMIN" --password "$KEYCLOAK_ADMIN_PASSWORD"

if [ -z "$user" ]; then
  echo "usage: make keycloak-ea-approver user=<username>" >&2
  echo "users of realm $REALM holding ea-editor:" >&2
  kc get roles/ea-editor/users -r "$REALM" --fields username \
    | jq -r '.[].username | select(startswith("service-account-") | not) | "  " + .' >&2
  exit 1
fi

# --- 1. the role, plain ------------------------------------------------------
if ! kc get "roles/$ROLE" -r "$REALM" >/dev/null 2>&1; then
  kc create roles -r "$REALM" -s "name=$ROLE" \
    -s "description=May approve, reject and lock EA elements and publish packages. Does not imply ea-editor."
  echo "keycloak-ea-approver.sh: created realm role $ROLE in realm $REALM."
fi
composite="$(kc get "roles/$ROLE" -r "$REALM" | jq -r '.composite')"
[ "$composite" = false ] \
  || die "role $ROLE is composite in realm $REALM; it must not imply other roles (remove its associated roles in the console)"

# --- 2. the user -------------------------------------------------------------
# Keycloak stores usernames lower-cased; `exact=true` still matches by prefix
# on some versions, so the jq filter is the real test.
uid="$(kc get users -r "$REALM" -q username="$user" -q exact=true --fields id,username \
  | jq -r --arg u "$user" '.[] | select(.username == ($u | ascii_downcase)) | .id')"
[ -n "$uid" ] || die "no user '$user' in realm $REALM"

kc add-roles -r "$REALM" --uid "$uid" --rolename "$ROLE"

roles="$(kc get "users/$uid/role-mappings/realm" -r "$REALM" | jq -r '[.[].name] | sort | join(", ")')"
case ", $roles," in
  *", $ROLE,"*) ;;
  *) die "$ROLE is still not mapped to '$user' (realm roles: $roles)" ;;
esac
case ", $roles," in
  *", ea-editor,"*) ;;
  *) echo "keycloak-ea-approver.sh: warning: '$user' does not hold ea-editor; approving does not imply writing." >&2 ;;
esac
echo "keycloak-ea-approver.sh: '$user' in realm $REALM now holds: $roles"
