#!/usr/bin/env bash
# Asserts that .env can actually bring the stack up, before anything deploys
# or provisions against it. Run by `make up`, `config`, `provision-app`,
# `dns-provision`, `dns-check`, `keycloak-seed-users`, `keycloak-ea-approver`
# and `s3-provision`.
#
# Three classes of problem, all of which used to surface far from .env:
#
#   1. A setting .env.example defines that this .env never got. .env is
#      copied once, by `make init`, and then lives on (gitignored) while
#      .env.example keeps growing -- so a variable added with a new service
#      is simply absent here. Compose interpolates an absent variable as an
#      empty string and deploys anyway, and the service says nothing about
#      .env: oauth2-proxy, handed an empty JARVIS_OAUTH_COOKIE_SECRET,
#      dies with "invalid configuration: missing setting: cookie-secret" and
#      crash-loops.
#   2. A value still at the `change-me` placeholder, or empty.
#   3. A value that is present and wrong in a way only the container finds
#      out: an oauth2-proxy cookie key that is not 16/24/32 bytes as *that
#      container* counts them (standard base64 is the usual near-miss -- see
#      section 3 below), or a LAN_IP this host does not own (the `dns`
#      service publishes its ports on that address, and a stale one fails
#      the bind and leaves every later service stuck in "Created").
#
# Section 3 also covers the one file outside .env that a deploy cannot be
# missing, openbao/seal.key, for the same reason the rest is here: its
# absence surfaces as a container dying on something that never names it.
#
# The two oauth2-proxy *client* secrets are deliberately not errors: Keycloak
# generates them when it imports the realm, so they cannot exist before the
# first deploy. They are warned about instead, which is also what makes the
# documented bootstrap order (deploy, then copy the secret out of the admin
# console) possible.
#
# Diagnostics go to stderr. Exit 0 = usable, 1 = do not deploy.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

ENV_FILE=.env
EXAMPLE_FILE=.env.example
PLACEHOLDER=change-me

errors=()
warnings=()

say() { printf '%s\n' "$@" >&2; }

# Values with no source other than .env, every one of which can be chosen
# freely before the first deploy. Per-app <APP>_DB_PASSWORD entries are added
# below, from APP_DATABASES.
REQUIRED=(
	POSTGRES_PASSWORD
	PGADMIN_PASSWORD
	KEYCLOAK_ADMIN_PASSWORD
	KEYCLOAK_DB_PASSWORD
	DNS_ADMIN_PASSWORD
	GRAFANA_ADMIN_PASSWORD
	MONITORING_DB_PASSWORD
	GRAFANA_LITELLM_DB_PASSWORD
	S3_ADMIN_ACCESS_KEY
	S3_ADMIN_SECRET_KEY
	S3_STS_SIGNING_KEY
	JARVIS_S3_SECRET_KEY
	OBSIDIAN_S3_SECRET_KEY
	EA_S3_SECRET_KEY
	DARKANGEL_S3_SECRET_KEY
	RABBITMQ_DEFAULT_PASS
	MORIA_AMQP_PASSWORD
	JARVIS_OAUTH_COOKIE_SECRET
	S3_ADMIN_OAUTH_COOKIE_SECRET
	PREFECT_AUTH_STRING
	PREFECT_S3_SECRET_KEY
	PREFECT_OAUTH_COOKIE_SECRET
	PORTAIL_OAUTH_COOKIE_SECRET
	LITELLM_MASTER_KEY
	LITELLM_SALT_KEY
	LITELLM_UI_PASSWORD
	LITELLM_PGVECTOR_API_KEY
	LITELLM_RAG_DB_PASSWORD
	LITELLM_REDIS_PASSWORD
	ANTHROPIC_API_KEY
	GEMINI_API_KEY
	OPENAI_API_KEY
	GITHUB_MCP_TOKEN
	OBSIDIAN_MCP_TOKEN
	RAG_MCP_TOKEN
	OBSIDIAN_MCP_S3_SECRET_KEY
	RAG_S3_SECRET_KEY
	PORTAIL_S3_SECRET_KEY
	AGENT_TEST_LITELLM_KEY
	AGENT_MUSIQUE_LITELLM_KEY
	AGENT_MUSIQUE_TOKEN
	AGENT_MUSIQUE_S3_SECRET_KEY
)

# oauth2-proxy encrypts its session cookie with these, and refuses to start
# unless the key is 16, 24 or 32 bytes -- raw, or base64url (not standard
# base64) of that many bytes -- so they are checked for length and alphabet,
# not just for being filled in.
COOKIE_SECRETS=(
	JARVIS_OAUTH_COOKIE_SECRET
	S3_ADMIN_OAUTH_COOKIE_SECRET
	PREFECT_OAUTH_COOKIE_SECRET
	PORTAIL_OAUTH_COOKIE_SECRET
)

# <var>:<service>:<realm>:<client>, for the secrets Keycloak itself generates
# on realm import. Warned about, never fatal: the first deploy is how the
# realm (and therefore the secret) comes to exist.
POST_BOOT=(
	JARVIS_OAUTH_CLIENT_SECRET:oauth2-proxy:jarvis:jarvis
	S3_ADMIN_OAUTH_CLIENT_SECRET:oauth2-proxy-infra:infra:s3-admin
	PREFECT_OAUTH_CLIENT_SECRET:oauth2-proxy-prefect:infra:prefect
	PORTAIL_OAUTH_CLIENT_SECRET:oauth2-proxy-portail:infra:portail
)

in_list() {
	local needle=$1 item
	shift
	for item in "$@"; do
		[ "$item" = "$needle" ] && return 0
	done
	return 1
}

# Variable names actually assigned in a dotenv file (so a commented-out
# PORTAINER_API_KEY in .env.example is not one of them).
keys_in() {
	sed -nE 's/^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=.*/\1/p' "$1" | sort -u
}

if [ ! -f "$ENV_FILE" ]; then
	say "check-env: $ENV_FILE not found (run 'make init' first)"
	exit 1
fi

post_boot_vars=()
for entry in "${POST_BOOT[@]}"; do
	post_boot_vars+=("${entry%%:*}")
done

# No mapfile: /bin/bash on a stock Mac is 3.2, and this runs on every `make up`.
env_keys=()
while read -r key; do
	[ -n "$key" ] || continue
	env_keys+=("$key")
done < <(keys_in "$ENV_FILE")

# --- 1. settings .env.example defines and this .env never got --------------
missing_keys=()
missing_post_boot=()
if [ -f "$EXAMPLE_FILE" ]; then
	while read -r key; do
		[ -n "$key" ] || continue
		if in_list "$key" "${post_boot_vars[@]}"; then
			missing_post_boot+=("$key")
		else
			missing_keys+=("$key")
		fi
	done < <(comm -23 <(keys_in "$EXAMPLE_FILE") <(keys_in "$ENV_FILE"))
fi

if [ "${#missing_keys[@]}" -gt 0 ]; then
	errors+=("$ENV_FILE is missing settings that $EXAMPLE_FILE defines: ${missing_keys[*]}")
fi

# --- 2. placeholders and empties -------------------------------------------
set -a
# shellcheck disable=SC1090
if ! . "./$ENV_FILE"; then
	set +a
	say "check-env: $ENV_FILE could not be read as shell (see the error above);" \
		"  Compose parses it more loosely than this, so a value that trips bash" \
		"  here -- an unquoted '#' or a stray quote, say -- may still reach a" \
		"  container, mangled."
	exit 1
fi
set +a

old_ifs="$IFS"
IFS=','
for app in ${APP_DATABASES:-}; do
	app="${app//[[:space:]]/}"
	[ -n "$app" ] || continue
	REQUIRED+=("$(printf '%s' "$app" | tr '[:lower:]' '[:upper:]')_DB_PASSWORD")
done
IFS="$old_ifs"

placeholder=()
empty=()
absent=()
for var in $(printf '%s\n' "${REQUIRED[@]}" | sort -u); do
	# Already reported as absent from .env by the diff above; don't say it twice.
	in_list "$var" ${missing_keys[@]+"${missing_keys[@]}"} && continue
	if ! in_list "$var" ${env_keys[@]+"${env_keys[@]}"}; then
		# Not in .env.example either -- e.g. the <APP>_DB_PASSWORD for an app
		# just added to APP_DATABASES by hand.
		absent+=("$var")
	elif [ -z "${!var:-}" ]; then
		empty+=("$var")
	elif [ "${!var}" = "$PLACEHOLDER" ]; then
		placeholder+=("$var")
	fi
done

if [ "${#placeholder[@]}" -gt 0 ]; then
	errors+=("still at the '$PLACEHOLDER' placeholder in $ENV_FILE: ${placeholder[*]}")
fi
if [ "${#absent[@]}" -gt 0 ]; then
	errors+=("not set in $ENV_FILE at all: ${absent[*]}")
fi
if [ "${#empty[@]}" -gt 0 ]; then
	errors+=("set but empty in $ENV_FILE: ${empty[*]}")
fi

# --- 3. present but unusable ------------------------------------------------
# Byte length of a value read the way oauth2-proxy reads it, or "" if it does
# not read as base64 at all. This mirrors pkg/encryption.SecretBytes exactly,
# and the "exactly" is the whole point: oauth2-proxy decodes with Go's
# base64.RawURLEncoding -- the *URL-safe* alphabet, padding stripped -- and
# silently falls back to the raw string when that fails. So a standard-base64
# key is not "base64 of 32 bytes" to it. `openssl rand -base64 32` emits a
# '+' or a '/' about three times in four, and each of those becomes a 44-byte
# raw key:
#   [main.go:52] invalid configuration:
#     cookie_secret must be 16, 24, or 32 bytes to create an AES cipher,
#     but is 44 bytes
# A check that accepted any base64 would wave that value straight through to
# the crash-loop it is here to prevent.
b64url_len() {
	local value=$1 out
	while [ "${value%=}" != "$value" ]; do value="${value%=}"; done
	case "$value" in *[!A-Za-z0-9_-]*) return 0 ;; esac
	value=$(printf '%s' "$value" | tr -- '-_' '+/')
	while [ $(( ${#value} % 4 )) -ne 0 ]; do
		value="${value}="
	done
	# -d, not --decode: GNU, busybox and BSD all accept -d, but busybox has
	# neither --decode nor -D -- and busybox is what `base64` is inside the
	# Alpine deploy container scripts/ci-deploy.sh runs make in, which
	# installs only bash/make/jq/git and no coreutils. With both of the old
	# spellings failing there, `set -o pipefail` above made this whole
	# pipeline non-zero, the `|| return 0` returned nothing, and a perfectly
	# good 32-byte key was reported as a raw 44-byte one -- a check that
	# passed on the dev machine and failed every CI deploy on the same file.
	# -D stays as the fallback for macOS releases that predate -d.
	out=$(printf '%s' "$value" | { base64 -d 2>/dev/null || base64 -D 2>/dev/null; } | wc -c) || return 0
	printf '%s' "${out//[[:space:]]/}"
}

for var in "${COOKIE_SECRETS[@]}"; do
	value="${!var:-}"
	[ -n "$value" ] && [ "$value" != "$PLACEHOLDER" ] || continue
	raw=$(printf '%s' "$value" | wc -c)
	raw=${raw//[[:space:]]/}
	dec=$(b64url_len "$value")
	# Either branch is accepted: oauth2-proxy tries the decode first and
	# keeps the raw bytes when it fails or yields an unusable length.
	case "$raw" in 16 | 24 | 32) continue ;; esac
	case "$dec" in 16 | 24 | 32) continue ;; esac
	case "$(b64url_len "$(printf '%s' "$value" | tr -- '+/' '-_')")" in
	16 | 24 | 32)
		# The common near-miss, and unguessable from the container's error
		# message: the value *is* 32 bytes of base64, just the wrong alphabet.
		errors+=("$var is standard base64, not base64url -- oauth2-proxy only decodes the URL-safe alphabet, so it takes this as a raw $raw byte key and dies with \"cookie_secret must be 16, 24, or 32 bytes to create an AES cipher, but is $raw bytes\". Keep the same key, change the alphabet: printf '%s\\n' \"\$$var\" | tr -- '+/' '-_'")
		;;
	*)
		errors+=("$var is $raw bytes ${dec:+(decoding to $dec) }-- oauth2-proxy only accepts a 16, 24 or 32 byte cookie key, raw or base64url; generate one with \"openssl rand -base64 32 | tr -- '+/' '-_'\"")
		;;
	esac
done

# SeaweedFS decodes the STS signing key as *standard* base64 (a Go []byte in
# its IAM JSON) and needs at least 16 bytes. A bad key is not fatal to it: it
# logs "Failed to load IAM configuration" and serves S3 with STS switched
# off, which nobody notices until a human's credential request fails.
sts="${S3_STS_SIGNING_KEY:-}"
if [ -n "$sts" ] && [ "$sts" != "$PLACEHOLDER" ]; then
	sts_len=""
	case "$sts" in
	*[!A-Za-z0-9+/=]*) ;;
	*) [ $(( ${#sts} % 4 )) -eq 0 ] && sts_len=$(b64url_len "$(printf '%s' "$sts" | tr -- '+/' '-_')") ;;
	esac
	if [ -z "$sts_len" ] || [ "$sts_len" -lt 16 ]; then
		errors+=("S3_STS_SIGNING_KEY is not padded standard base64 of at least 16 bytes -- SeaweedFS would start with STS silently off; generate one with \"openssl rand -base64 32\"")
	fi
fi

# Moria embeds this in amqp://moria:<password>@rabbitmq:5672/moria, so a
# reserved URL character would break the connection string, not the broker.
if [ -n "${MORIA_AMQP_PASSWORD:-}" ] && [ "$MORIA_AMQP_PASSWORD" != "$PLACEHOLDER" ] \
	&& ! [[ "$MORIA_AMQP_PASSWORD" =~ ^[A-Za-z0-9]+$ ]]; then
	errors+=("MORIA_AMQP_PASSWORD must be letters and digits only (it goes into an amqp:// URL); generate one with \"openssl rand -hex 24\"")
fi

# The portal (AI repo) embeds this in postgresql+psycopg://portail:<password>@...,
# so a reserved URL character would break the connection string.
if [ -n "${PORTAIL_DB_PASSWORD:-}" ] && [ "$PORTAIL_DB_PASSWORD" != "$PLACEHOLDER" ] \
	&& ! [[ "$PORTAIL_DB_PASSWORD" =~ ^[A-Za-z0-9]+$ ]]; then
	errors+=("PORTAIL_DB_PASSWORD must be letters and digits only (it goes into a postgresql:// URL); generate one with \"openssl rand -hex 24\"")
fi
if [ -n "${RAG_DB_PASSWORD:-}" ] && [ "$RAG_DB_PASSWORD" != "$PLACEHOLDER" ] \
	&& ! [[ "$RAG_DB_PASSWORD" =~ ^[A-Za-z0-9]+$ ]]; then
	errors+=("RAG_DB_PASSWORD must be letters and digits only (it goes into a postgresql:// URL); generate one with \"openssl rand -hex 24\"")
fi

# Prefect's basic auth splits the string on its first ':'. Without one, every
# API call -- the UI's and prefect-flows' alike -- is refused with a bare 401.
if [ -n "${PREFECT_AUTH_STRING:-}" ] && [ "$PREFECT_AUTH_STRING" != "$PLACEHOLDER" ] \
	&& ! [[ "$PREFECT_AUTH_STRING" =~ ^[^:]+:.+$ ]]; then
	errors+=("PREFECT_AUTH_STRING must be user:password (e.g. \"admin:\$(openssl rand -hex 16)\")")
fi

# The GitHub MCP token is what keeps the agent to "propose, never merge": only a fine-grained
# token can be limited to chosen repositories (a classic ghp_ token reaches every repo its owner
# does), so a classic one is refused. Which permissions it carries is the owner's to set (README).
if [ -n "${GITHUB_MCP_TOKEN:-}" ] && [ "$GITHUB_MCP_TOKEN" != "$PLACEHOLDER" ] \
	&& [[ "$GITHUB_MCP_TOKEN" != github_pat_* ]]; then
	errors+=("GITHUB_MCP_TOKEN must be a fine-grained token (github_pat_...) limited to chosen repositories; a classic token cannot be scoped")
fi

# A partly set SMB share would silently leave the backups on the local disk (or
# mount a bogus device): all three keys or none. Set them in the vault
# (infra/env), not here: `make up` re-renders .env from it.
smb_set=()
smb_unset=()
for var in BACKUPS_SMB_SHARE BACKUPS_SMB_USER BACKUPS_SMB_PASSWORD; do
	if [ -n "${!var:-}" ]; then smb_set+=("$var"); else smb_unset+=("$var"); fi
done
if [ "${#smb_set[@]}" -gt 0 ] && [ "${#smb_unset[@]}" -gt 0 ]; then
	errors+=("backups SMB share is partly configured: set ${smb_set[*]}, but empty: ${smb_unset[*]} -- set all three or none, in the vault (make vault-cli args=\"kv patch -mount=infra env KEY=...\"; password, prompted silently: read -rs P && printf '%s' \"\$P\" | make vault-cli args=\"kv patch -mount=infra env BACKUPS_SMB_PASSWORD=-\"; unset P), then redeploy")
fi
if [ "${#smb_unset[@]}" -eq 0 ] && ! [[ "$BACKUPS_SMB_SHARE" =~ ^//[^/]+/.+ ]]; then
	errors+=("BACKUPS_SMB_SHARE must look like //host/share (e.g. //192.168.1.142/infra-backups), not smb://... or a bare host")
fi
if [ -z "${LAN_IP:-}" ]; then
	errors+=("LAN_IP is not set in $ENV_FILE")
else
	addrs="$( { { ifconfig 2>/dev/null || ip -4 -o addr show 2>/dev/null; } \
		| grep -oE 'inet (addr:)?[0-9.]+' | grep -oE '[0-9.]+$'; \
		ipconfig.exe 2>/dev/null | grep -i 'IPv4' | grep -oE '([0-9]+\.){3}[0-9]+'; } \
		|| true)"
	# The Makefile passes INFRA_HOST; standalone, derive it from a
	# ssh://user@host DOCKER_HOST so the check still means something.
	infra_host="${INFRA_HOST:-}"
	if [ -z "$infra_host" ] && [[ "${DOCKER_HOST:-}" =~ ^ssh://([^@/]+@)?([^:/]+) ]]; then
		infra_host="${BASH_REMATCH[2]}"
	fi
	if [ -n "${DOCKER_HOST:-}" ] && [ -n "$infra_host" ]; then
		# The addresses of *this* machine say nothing here: the ports are
		# published on the remote daemon's host, which is the one that has
		# to own LAN_IP.
		if [ "$LAN_IP" != "$infra_host" ]; then
			errors+=("LAN_IP=$LAN_IP but DOCKER_HOST targets $infra_host")
		fi
	# A unix:// socket is a daemon on this machine, same as no DOCKER_HOST.
	elif { [ -z "${DOCKER_HOST:-}" ] || [[ "$DOCKER_HOST" == unix://* ]]; } && [ -n "$addrs" ] \
		&& ! printf '%s\n' "$addrs" | grep -qxF "$LAN_IP"; then
		errors+=("LAN_IP=$LAN_IP is not an address on this host (have: $(echo $addrs))")
	fi
fi

# openbao/seal.key is bind-mounted into the openbao container as a file. A
# bind mount whose source does not exist gets auto-created by Docker as an
# empty *directory*, so a missing key does not fail the deploy -- it starts
# OpenBao against a directory, which dies on "is a directory" and takes the
# secret store down with it. A key of the wrong size fails later and more
# obscurely: the static seal is AES-256 and takes 32 bytes, nothing else.
# Not gated on .env, because this file is generated (`make seal-key`), not
# copied, and a checkout that ran `make init` before OpenBao existed has none.
SEAL_KEY=openbao/seal.key
# -d first: a directory is not -f either, so testing -f first made this
# branch unreachable and reported the directory as merely missing.
if [ -d "$SEAL_KEY" ]; then
	errors+=("$SEAL_KEY is a directory, which is what Docker leaves behind when the stack was deployed without it. Remove it and run 'make seal-key'.")
elif [ ! -f "$SEAL_KEY" ]; then
	errors+=("$SEAL_KEY is missing -- openbao would start against an auto-created directory and die. Generate it with 'make seal-key' (it is gitignored; back it up, it is what decrypts the vault).")
else
	seal_size=$(wc -c <"$SEAL_KEY")
	seal_size=${seal_size//[[:space:]]/}
	if [ "$seal_size" != "32" ]; then
		errors+=("$SEAL_KEY is $seal_size bytes; OpenBao's static seal only accepts a 32-byte key. If the vault has never been initialised, delete it and run 'make seal-key'; if it has, restore the real key from your backup -- nothing else can decrypt openbao-data.")
	fi
fi

# --- grafana alert delivery (warning only) ----------------------------------
# Not an error: alerts are not a precondition for deploying the stack, and the
# vault may not hold this key yet when a merge triggers a deploy.
if [ -z "${GRAFANA_NTFY_TOKEN:-}" ] || [ "${GRAFANA_NTFY_TOKEN:-}" = "$PLACEHOLDER" ]; then
	warnings+=("GRAFANA_NTFY_TOKEN is unset in $ENV_FILE -- Grafana alerts will fire but ntfy will refuse them; run 'make ntfy-provision app=grafana topic=alerts', then 'make vault-seed'")
fi

# --- the client secrets Keycloak has to generate first ----------------------
for entry in "${POST_BOOT[@]}"; do
	var=${entry%%:*}
	rest=${entry#*:}
	service=${rest%%:*}
	rest=${rest#*:}
	realm=${rest%%:*}
	client=${rest#*:}
	value="${!var:-}"
	if in_list "$var" ${missing_post_boot[@]+"${missing_post_boot[@]}"}; then
		state="not in $ENV_FILE at all"
	elif [ -z "$value" ]; then
		state="empty"
	elif [ "$value" = "$PLACEHOLDER" ]; then
		state="still '$PLACEHOLDER'"
	else
		continue
	fi
	warnings+=("$var is $state, so $service will crash-loop on \"missing setting: client-secret\". Copy it from the Keycloak admin console (realm $realm -> Clients -> $client -> Credentials) into $ENV_FILE, then redeploy.")
done

if [ "${#warnings[@]}" -gt 0 ]; then
	for warning in "${warnings[@]}"; do
		say "check-env: warning: $warning"
	done
fi

if [ "${#errors[@]}" -gt 0 ]; then
	for error in "${errors[@]}"; do
		say "check-env: $error"
	done
	if [ "${#missing_keys[@]}" -gt 0 ]; then
		say "" \
			"  Those were added to $EXAMPLE_FILE after this $ENV_FILE was created." \
			"  Compose interpolates an absent variable as an empty string and" \
			"  deploys anyway, so the failure would show up as a container dying on" \
			"  its own config rather than as anything naming $ENV_FILE. Append them:" \
			""
		for key in "${missing_keys[@]}"; do
			say "    $(grep -m1 -E "^[[:space:]]*$key=" "$EXAMPLE_FILE")"
		done
		say "" \
			"  and fill each one in -- 'grep -B4 -n <VAR> $EXAMPLE_FILE' shows what" \
			"  it is for."
	fi
	exit 1
fi

exit 0
