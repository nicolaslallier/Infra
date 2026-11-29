#!/usr/bin/env bash
# Render .portainer-inventory.env -- the homelab inventory's Portainer key and bearer token -- from
# the vault (KV v2, infra/homelab-inventory), into the checkout the Docker daemon mounts it from.
#
# Never infra/env: that one is rendered into .env, which goes to Portainer as every stack's env.
# The file is written by a throwaway container on the target daemon (the laptop, when make runs on
# the Mac with DOCKER_HOST=ssh://...), from stdin, so the secrets cross no command line and are
# never written on this machine. Mode 0444, not 0400 for the service's uid: every CI deploy hands
# the laptop checkout back to CHECKOUT_OWNER (ci-deploy.sh, find ... chown), which would leave a
# 0400 file unreadable to uid 10001 and the service unable to restart. That host's checkout is
# single-user and already holds .portainer.env and .openbao.env, far stronger keys.
#
# Usage: scripts/inventory-env.sh   (make inventory-env; PORTAINER_INFRA_DIR as for make up)
set -euo pipefail
cd "$(dirname "$0")/.."

MOUNT="infra"
SECRET="homelab-inventory"
FILE=".portainer-inventory.env"
HELPER_IMAGE="alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"

die() { echo "inventory-env.sh: $*" >&2; exit 1; }

# The checkout's path as the daemon sees it (same rule as portainer-stack.sh).
daemon_dir() { # <path>
  case "$1" in
    /mnt/[a-z]/*) printf '/run/desktop/mnt/host/%s' "${1#/mnt/}" ;;
    *) printf '%s' "$1" ;;
  esac
}

[ -f .openbao.env ] || die ".openbao.env not found -- run 'make vault-init' first."
# shellcheck disable=SC1091
. ./.openbao.env
: "${BAO_TOKEN:?inventory-env.sh: BAO_TOKEN not set in .openbao.env}"
export BAO_TOKEN
# shellcheck source=lib/bao.sh
. scripts/lib/bao.sh

secret_json="$(bao kv get -format=json -mount="$MOUNT" "$SECRET" | jq -c '.data.data' || true)"
[ -n "$secret_json" ] && [ "$secret_json" != null ] \
  || die "$MOUNT/$SECRET is empty or unreadable (create it first: CLAUDE.md \"The homelab inventory\")."

# Keys are checked by name; a value is never printed.
for k in PORTAINER_API_KEY HOMELAB_INVENTORY_TOKEN; do
  jq -e --arg k "$k" '(.[$k] // "") | type == "string" and length > 0 and (test("[\\n\\r]") | not)' \
    <<<"$secret_json" >/dev/null || die "$MOUNT/$SECRET lacks a usable $k"
done
jq -e '.HOMELAB_INVENTORY_TOKEN | length >= 32' <<<"$secret_json" >/dev/null \
  || die "HOMELAB_INVENTORY_TOKEN is under 32 characters (openssl rand -hex 32)"

dir="$(daemon_dir "${PORTAINER_INFRA_DIR:-$PWD}")"
jq -r '"# Rendered by make inventory-env from OpenBao infra/homelab-inventory. Do not edit, do not commit.",
       "HOMELAB_INVENTORY_TOKEN=\(.HOMELAB_INVENTORY_TOKEN)",
       "PORTAINER_API_KEY=\(.PORTAINER_API_KEY)",
       "PORTAINER_BASE_URL=\(.PORTAINER_BASE_URL // "https://portainer:9443")"' <<<"$secret_json" \
  | MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' \
    docker run --rm -i --network none --user 0 -v "$dir:/repo" --entrypoint sh "$HELPER_IMAGE" -c '
      set -e
      [ -f /repo/docker-compose.portainer.yml ] || { echo "no docker-compose.portainer.yml in the mounted dir: not the checkout" >&2; exit 1; }
      [ ! -d "/repo/$1" ] || { echo "/repo/$1 is a directory (a bind mount created it): remove it first" >&2; exit 1; }
      # A failed write must not leave the key behind (an untracked .new also trips sync_host_checkout).
      # No single quote anywhere in this script: it is itself single-quoted, and one would hand
      # the rest to the host bash (set -u: "$1: unbound variable"). $1 is a fixed file name.
      trap "rm -f /repo/$1.new" EXIT
      umask 077
      cat > "/repo/$1.new"
      chmod 0444 "/repo/$1.new"
      mv -f "/repo/$1.new" "/repo/$1"' sh "$FILE" \
  || die "could not write $FILE into $dir"

echo "inventory-env.sh: wrote $FILE in $dir (keys: HOMELAB_INVENTORY_TOKEN, PORTAINER_API_KEY, PORTAINER_BASE_URL)."
echo "  Then: make inventory-up (recreates homelab-inventory only; Portainer is not restarted)."
