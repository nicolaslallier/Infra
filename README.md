# Infra

Shared backing infrastructure — the "common group" — for sibling application
repos (`Jarvis` and others). A single Docker Compose stack provides NGINX,
PostgreSQL 18 with pgvector, pgAdmin, Keycloak, SeaweedFS (S3), RabbitMQ, OpenBao,
Portainer, Technitium DNS, and an LGTM monitoring stack (Grafana, Prometheus,
Loki, Tempo, Alloy).
Application repos stay independent: they don't run their own database or
proxy, they just join this stack's Docker network.

**NGINX is the only ingress for application traffic.** It is the sole
container fronting backend services — 80/443 for HTTP(S), 5432 (TCP
passthrough) for Postgres, and 5672 (TCP passthrough) for RabbitMQ AMQP.
Postgres, pgAdmin, Keycloak, SeaweedFS (S3), RabbitMQ, OpenBao, Grafana, and
the rest of the monitoring backends publish nothing themselves; they're
reachable only on the shared `infra-net` Docker network or through NGINX.
A separate `dns` container publishes its own ports too — it's a top-level
infra service in its own right, not something NGINX can front. See "DNS"
below.

## Runtime

This stack runs on **Docker Desktop for Mac**, sized 6 CPU / 12 GB / 100 GB
under Settings → Resources, with its disk image on the external
`/Volumes/Docker` volume (Settings → Resources → Advanced → "Disk image
location").

```bash
make docker-start   # launch Docker Desktop and wait for its daemon
make docker-stop    # quit it (takes the whole stack down with it)
```

`make check-docker` runs before `make up` and `make config`. It verifies more
than "is Docker running": that the daemon is actually Docker Desktop and not
a leftover `colima` context, that the external volume holding the disk image
is mounted, that this repo sits under a directory Docker Desktop shares, and
that the VM is sized for the stack. See "Runtime: Docker Desktop" in
`CLAUDE.md` for what each of those failures looks like when it isn't caught.

Enable Settings → General → "Start Docker Desktop when you sign in" to bring
the stack up at login — but **don't let it start with `/Volumes/Docker`
unmounted**: Docker Desktop builds a fresh empty VM in the default location
instead of refusing, which loses every volume until you point it back.

### Migrating from Colima

This stack previously ran on a bridged Colima VM. Named volumes live inside
the daemon's VM, so switching to Docker Desktop does not bring Postgres,
Keycloak, object-store, Grafana or RabbitMQ data with it. With the stack stopped on
both daemons:

```bash
make migrate-volumes DRY=1   # list what would be copied
make migrate-volumes         # colima -> desktop-linux
```

Nothing on the Colima side is modified, and volumes that already hold data on
Docker Desktop are skipped (`OVERWRITE=1` to replace them). Two settings also
change meaning:

- **`LAN_IP` in `.env` is now this Mac's LAN IP**, not the VM's — Docker
  Desktop publishes ports on the host. Move the router's static DHCP
  reservation to the Mac, and find the address with `ipconfig getifaddr en1`.
- **`docker context`** must point at `desktop-linux`; `make check-docker`
  fails loudly if it still points at `colima`, because the stack would
  otherwise come up healthy-looking on the old VM's volumes.

## First run

```bash
make init      # creates infra-net, local dev certs, OpenBao's seal key, copies .env.example -> .env
```

Edit `.env` and set real passwords (`POSTGRES_PASSWORD`, `PGADMIN_PASSWORD`,
`KEYCLOAK_ADMIN_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`, `S3_ADMIN_SECRET_KEY`,
`RABBITMQ_DEFAULT_PASS`, `MORIA_AMQP_PASSWORD`, `MONITORING_DB_PASSWORD`,
`GRAFANA_LITELLM_DB_PASSWORD`, and one
`<APPNAME>_DB_PASSWORD` per entry in `APP_DATABASES`, including
`KEYCLOAK_DB_PASSWORD` and `GRAFANA_DB_PASSWORD`), plus the
oauth2-proxy cookie keys (`JARVIS_OAUTH_COOKIE_SECRET`,
`S3_ADMIN_OAUTH_COOKIE_SECRET`, `PREFECT_OAUTH_COOKIE_SECRET` — `openssl rand -base64 32 | tr -- '+/'
'-_'` each; the `tr` matters, see below).
`make check-env` lists whatever is still missing, so you don't have to work
that list out by hand:

```bash
make check-env    # run by up / config / provision-* / dns-* anyway
make hosts        # prints /etc/hosts lines to add (not applied automatically)
```

`make up` deploys this stack through Portainer's API (see "Portainer" below
and CLAUDE.md "Portainer-managed stack"), so Portainer needs to exist and
hold an API key before `make up` can run. On a machine where this stack has
never run before, bootstrap that with a one-time plain-compose bring-up —
it's what gets NGINX (and so the Portainer UI) reachable in the first
place:

```bash
docker compose up -d   # one-time bootstrap only, so nginx/dns exist
make portainer-up      # start Portainer itself (its own compose project)
```

Within a few minutes of that first start, create the admin account at
`https://portainer.infra.famillelallier.net` (it locks the signup form
after that window; `make portainer-restart` reopens it), then create an
access token (My account → Access tokens) and put it in `.portainer.env`
(gitignored, not `.env` — see "Portainer" below):

```
PORTAINER_API_KEY=<the token>
```

Now stop the bootstrap containers — Portainer won't create a stack whose
name matches a compose project it already knows about, even a stopped one
— and let Portainer deploy for real:

```bash
docker compose down   # no -v: keeps the volumes/data step 2 initialised
make up               # Portainer creates stack `infra` from GitHub main
```

`make up` renders `.env` from the vault first (see "Rendering at deploy
time" under "Secrets" below) — before the first `make vault-init` there is
nothing to render from, so it says so and deploys the `.env` you edited in
step 2. It also refuses to run unless this checkout is on `main`, clean,
and at `origin/main`, since Portainer deploys from GitHub rather than your
working tree, and only from the main checkout (not a worktree). Every
`make up` recreates every container, so expect a brief outage (including a
momentary LAN DNS drop) on each redeploy, not just the first one.

The cert script prints a `sudo security add-trusted-cert ...` command to
trust the local CA in macOS's keychain — run that yourself if you want
browsers to stop warning about the self-signed cert.

pgAdmin: `https://pgadmin.famillelallier.net`
Keycloak: `https://keycloak.famillelallier.net` (admin console at
`/admin/master/console/`)
Grafana: `https://grafana.infra.famillelallier.net`
S3 (SeaweedFS): API `https://s3.infra.famillelallier.net` (apps on
`infra-net`: `http://s3:8333`), admin UI
`https://s3-admin.infra.famillelallier.net` (Keycloak realm `infra`, group
`s3-admin`)
Prefect: `https://prefect.infra.famillelallier.net` (Keycloak realm `infra`,
group `prefect`, then `PREFECT_AUTH_STRING`; flows go in `prefect/flows/`)
RabbitMQ management: `https://rabbitmq.infra.famillelallier.net` (AMQP at
`127.0.0.1:5672` from the host, or `rabbitmq:5672` on `infra-net`)
Portainer: `https://portainer.infra.famillelallier.net` (admin account and
access token already created above — see "Portainer" below)
Postgres: `psql -h 127.0.0.1 -p 5432 -U postgres` (or `make psql`)
OpenBao (the vault): `https://vault.infra.famillelallier.net` (log in with
the root token from `.openbao.env` after `make vault-init` — see "Secrets"
below; apps on `infra-net` use `http://openbao:8200`)
Heaven (backups): `https://heaven.infra.famillelallier.net` (read-only
snapshot list and health, no login — its own Portainer stack, see
github.com/nicolaslallier/Heaven)

### Moria's RabbitMQ account

Vhost `moria`, user `moria` (no management tag, no access to `/`), URL
`amqp://moria:<password>@rabbitmq:5672/moria`. The password is
`MORIA_AMQP_PASSWORD`, kept in the vault like every other secret
(`openssl rand -hex 24`: letters and digits only, it goes into a URL;
`check-env` rejects anything else).

**Order matters: `make up`, `pull` and `config` fail until
`MORIA_AMQP_PASSWORD` is in the vault.**

1. Infra: `make vault-cli args="kv patch -mount=infra env MORIA_AMQP_PASSWORD=..."`,
   then `make vault-env`, then `make up`, then `make rabbitmq-provision app=moria`.
2. Moria: set the Portainer variable `MORIA_AMQP_PASSWORD` of the Moria stack to
   the same value, then deploy the Moria stack.

Re-run `make rabbitmq-provision app=moria` after a password rotation, and
after the `rabbitmq-data` volume is wiped (`make clean`, a new host): a fresh
volume only recreates `RABBITMQ_DEFAULT_USER`, so the `moria` vhost and user
are gone until you do.

### Keeping an existing `.env` in step with `.env.example`

`.env` is copied from `.env.example` once and is gitignored, so a `.env`
created months ago is missing every setting added since — a new service's
variables are simply absent from it. Compose interpolates an absent
variable as an **empty string and deploys anyway**, so the symptom is a
container dying on its own config with nothing pointing back at `.env`:

```
[main.go:52] invalid configuration:
  missing setting: cookie-secret
  missing setting: client-secret or client-secret-file
```

That is an `oauth2-proxy` handed empty secrets.
`make check-env` diffs the two files and prints the lines to append:

```
check-env: .env is missing settings that .env.example defines: JARVIS_OAUTH_COOKIE_SECRET
...
    JARVIS_OAUTH_COOKIE_SECRET=change-me
```

Append them, fill each in (`grep -B4 -n <VAR> .env.example` says what it is
for), and re-run. Do this after every `git pull` that adds a service. The
one value `check-env` only warns about is an oauth2-proxy **client** secret:
Keycloak generates it during realm import, so it cannot exist until after
the first deploy — see the Jarvis login section below.

### Registering the Postgres server inside pgAdmin

`postgres` has no LAN hostname of its own — only pgAdmin does
(`pgadmin.famillelallier.net`). Don't guess a hostname like
`postgresql.famillelallier.net` in the "Register Server" dialog; it doesn't
exist and the connection will be refused. pgAdmin and `postgres` are both
containers on `infra-net`, so pgAdmin reaches Postgres directly by Compose
service name:

- **Host**: `postgres`
- **Port**: `5432`
- **Username / Password**: your `POSTGRES_USER` / `POSTGRES_PASSWORD`

(The `127.0.0.1:5432` address above is for connecting from your host
machine via `psql` — it's a different path than pgAdmin uses.)

### Portail (AI repo)

`https://portail.infra.famillelallier.net` is the AI repo's web portal
(image `ghcr.io/nicolaslallier/ai-portail`), its own Portainer stack from
`deploy/portainer-stack.yml` in github.com/nicolaslallier/AI — not a row of
`stacks.conf`, which only deploys this repo's compose files (like Heaven or
Moria). The vhost is `nginx/conf.d/portail.conf`, a copy of the AI repo's
`deploy/nginx/portail.conf`. DNS and certificate ride the
`*.infra.famillelallier.net` wildcard: nothing to add.

Login reuses the Jarvis oauth2-proxy (`192.168.1.63:4180`, realm `jarvis`):
whoever can log into Jarvis gets the portal, and one login covers both
(cookie on `.famillelallier.net`). Sign-in round-trips through
`https://jarvis.famillelallier.net/oauth2/callback`, then back to the portal.
The portal trusts `X-Auth-Request-Email`, which nginx always overwrites from
oauth2-proxy: the Keycloak user needs a verified email, or every API call is
a 401.

**Order matters: `make up`, `pull` and `config` fail until
`PORTAIL_DB_PASSWORD` is in the vault.**

The AI repo deploys the portal itself: on a push to `main`, its Deploy job on
`runner-ai` (label `ai`, no Docker socket) reads `PORTAIL_DB_PASSWORD` and
`PORTAIL_LITELLM_CLE` from the vault secret `infra/portail` and calls
Portainer's API (`scripts/portainer-stack.sh up`). Its token reads that secret
and nothing else: the AI repo is public and `runner-ai` is the weakest link,
so it never sees `infra/env`. The values live only in the vault, never in a commit.

**`PORTAIL_DB_PASSWORD` is kept twice and both copies must match**:
`infra/env` (this stack's `check-env` and `make provision-app` read it from
`.env`, rendered from `infra/env`) and `infra/portail` (the AI deploy). Rotate
both together, then `make provision-app app=portail`.
**`PORTAIL_S3_SECRET_KEY` is kept twice too**: `infra/env` (`check-env`,
`make s3-provision`) and `infra/portail` (the Portail's vault view, S3 identity
`portail`, `Read,Write,List` on bucket `obsidian`; the code writes only under
`01 - Projets/*/Docs/`). Missing from `infra/portail`, the Portail starts with
the vault off. Rotate: new value in both, then
`make s3-provision app=portail bucket=obsidian actions=Read,Write,List` and
redeploy the Portail.

1. Database: `openssl rand -hex 24` (letters and digits only, it goes into a
   URL; `check-env` rejects anything else), then
   `make vault-cli args="kv patch -mount=infra env PORTAIL_DB_PASSWORD=... APP_DATABASES=<current list>,portail"`,
   `make vault-env`, `make provision-app app=portail`.
   S3 (before merging the change that requires it, or `check-env` fails the
   Deploy): `openssl rand -hex 24`, then
   `make vault-cli args="kv patch -mount=infra env PORTAIL_S3_SECRET_KEY=..."`,
   `make vault-cli args="kv patch -mount=infra portail PORTAIL_S3_SECRET_KEY=<same> PORTAIL_COFFRE_PREFIXE=<value of ORGANIZER_VAULT_PREFIX>"`,
   `make vault-env`, `make s3-provision app=portail bucket=obsidian actions=Read,Write,List`.
2. LiteLLM key: in `https://litellm.infra.famillelallier.net/ui` → Virtual
   Keys → Create, alias `portail`, models limited to those in the AI repo's
   `agents.yaml`'s `modeles_permis` (today `qwen3.8:27b-mlx`,
   `gemma4:26b-a4b-it-qat`, `qwen3.6:35b-a3b` and the three `cloud-*`). Or
   with the master key:

   ```bash
   curl -sS https://litellm.infra.famillelallier.net/key/generate \
     -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
     -d '{"key_alias":"portail","models":["qwen3.8:27b-mlx","gemma4:26b-a4b-it-qat","qwen3.6:35b-a3b","cloud-anthropic","cloud-openai","cloud-gemini"]}'
   ```

   Add a model to the key when `agents.yaml` gains one (`/key/update`
   replaces the whole list, so read it first; run from this checkout on the homelab, with the
   stack up -- each step stops the chain if it fails, so an empty list never reaches the key):

   ```bash
   M=$(make -s vault-cli args="kv get -field=LITELLM_MASTER_KEY -mount=infra env") && [ -n "$M" ] &&
   U=https://litellm.infra.famillelallier.net && C=(--cacert certs/infra-ca.crt -fsS -H "Authorization: Bearer $M") &&
   T=$(curl "${C[@]}" "$U/key/list?key_alias=portail&return_full_object=true" | jq -er '.keys[0].token') &&
   L=$(curl "${C[@]}" "$U/key/info?key=$T" | jq -ec '.info.models + ["<model>"] | unique') &&
   curl "${C[@]}" -H 'Content-Type: application/json' -d "{\"key\":\"$T\",\"models\":$L}" "$U/key/update" | jq -c .models
   ```

   Each of its deployments in `litellm/config.yaml` needs a `timeout` and
   `num_retries: 0`, with the sum of the timeouts < 840 (the Portail's 840 s
   read budget); list it in `PORTAIL_MODELS` in `scripts/test_litellm_provision.py`.
3. The AI deploy's secret, its policy and its token
   (`openbao/policies/portail-deploy.hcl`: `read` on `infra/data/portail`,
   nothing else; the `default` policy every token carries already allows
   `renew-self` and `lookup-self`):

   ```bash
   make vault-cli args="kv put -mount=infra portail PORTAIL_DB_PASSWORD=<same as step 1> PORTAIL_LITELLM_CLE=sk-..."
   make vault-cli args="policy write portail-deploy -" < openbao/policies/portail-deploy.hcl
   make vault-cli args="token create -policy=portail-deploy -period=768h -orphan -display-name=ai-portail-deploy -field=token"
   ```

   The token is shown once; it goes into the AI repo's `BAO_TOKEN`. It is
   periodic: 32 days without a renewal and it expires, so the deploy job should
   renew it (`POST /v1/auth/token/renew-self`) on each run. Check its reach
   with `curl -sS -o /dev/null -w '%{http_code}\n' --cacert certs/infra-ca.crt -H "X-Vault-Token: <token>" https://vault.infra.famillelallier.net/v1/infra/data/env` (must print 403). Revoke
   an old one with `make vault-cli args="token revoke -accessor <accessor>"`.
4. github.com/nicolaslallier/AI (public): Settings → Environments → new
   environment `production`, deployment branches limited to `main`, holding
   the secrets `BAO_TOKEN` (step 3) and `PORTAINER_API_KEY` (environment
   secrets, not repo secrets: a job from any other branch cannot read them).
   Settings → Actions → General → "Fork pull request workflows from outside
   collaborators" = "Require approval for all outside collaborators": a fork
   PR brings its own workflow file and can target the `ai` label. Repo variable
   `INFRA_CA_CERT_PATH` only if not `/etc/ai/infra-ca.crt`, where `runner-ai`
   mounts `certs/infra-ca.crt`. Then, with `GH_RUNNER_TOKEN_AI` in
   `.runner.env` and this compose on `main`, `make runners-up`.

**What `runner-ai` does and does not guarantee between jobs.** It is
`EPHEMERAL` (fresh registration per job), `UNSET_CONFIG_VARS` keeps the
registration PAT out of the jobs' environment, and its jobs run as the
`runner` user with `no-new-privileges` (the image's passwordless `sudo` no longer works),
with `/_work`, `/tmp` and `/home/runner` on tmpfs, wiped at every restart. But
`restart` reuses the container: `/actions-runner`, which the image makes
`runner`-owned (the runner's own binaries), survives, so a job could still
plant code that runs in the next one. A fresh container per job needs
something outside Compose to recreate it (e.g. actions-runner-controller);
until then the gate is the fork-PR approval above plus the `production`
environment.

### RAG (RAG repo)

The RAG service (github.com/nicolaslallier/RAG): search and answers over the
Obsidian vault and the code. Two containers, `rag` (API, port 8000) and
`rag-indexeur`, on `infra-net`, in the RAG repo's own Portainer stack
(`deploy/portainer-stack.yml`) — not a row of `stacks.conf`, no vhost, no
published port, no Prometheus target. This repo provides its database, a
read-only S3 identity on the vault, a LiteLLM key limited to local models,
its vault secret's policy and its runner, and registers its MCP server in
LiteLLM (step 7). The RAG stack now runs in the MacBook's Colima VM
(`192.168.1.130`, port 8000 in plain HTTP; see the RAG repo's README), so LiteLLM
reaches its MCP server by LAN IP, not over `infra-net`.

| Item | Value | Provided by |
|---|---|---|
| Network | `infra-net` (external); no published port, no NGINX vhost | Infra |
| Stack | Portainer `rag`, services `rag` (API, port 8000) and `rag-indexeur` | RAG |
| Image | `ghcr.io/nicolaslallier/rag:sha-<7 chars>` (private package) | RAG |
| Database | database `rag`, role `rag`, host `postgres:5432`, `RAG_DB_PASSWORD` (letters and digits only); `vector` created by `make provision-app`, `unaccent`/`pg_trgm` by the RAG migration | Infra provisions, RAG migrates |
| OpenBao | KV v2 secret `infra/rag` (API path `infra/data/rag`), policy `rag-deploy`; keys `RAG_DB_PASSWORD`, `RAG_LITELLM_CLE`, `RAG_JETON`, `RAG_JETON_PRIVE` (optional), `RAG_JETON_REINDEXER`, `RAG_GITHUB_JETON`, `RAG_S3_SECRET_KEY`, `RAG_COFFRE_PREFIXE` (optional), `RAG_MONITORING_DB_PASSWORD` (`openssl rand -hex 24`, for the role `monitoring` of the RAG's postgres-exporter) | Infra (policy), Nicolas (values) |
| LiteLLM | `http://litellm:4000`, key alias `rag`, team `agents` (local models only) | Infra |
| S3 | `http://s3:8333`, bucket `obsidian`, identity `rag` **`Read,List`**, `RAG_S3_SECRET_KEY`; `RAG_COFFRE_PREFIXE` = `ORGANIZER_VAULT_PREFIX` | Infra |
| GitHub | `RAG_GITHUB_JETON`: fine-grained, `Contents: Read` on `nicolaslallier/*` | Nicolas |
| MCP | LiteLLM `mcp_servers.rag` → `http://192.168.1.130:8000/mcp`, bearer `RAG_MCP_TOKEN` (= `RAG_JETON`, `public-maison` visibility), teams `[admin]`; seven read-only tools `rag_chercher`, `rag_lister`, `rag_repondre`, `rag_chemin`, `rag_expliquer`, `rag_sources`, `rag_fichiers` | Infra (config), RAG (server) |
| Metrics | postgres-exporter `192.168.1.130:9187` (same image and flags as the Infra's), job `postgres`, `cluster="rag"`, dashboard **PostgreSQL** | RAG (exporter), Infra (scrape) |
| Runner | `runner-rag`, label `rag`, repo `nicolaslallier/RAG`, `GH_RUNNER_TOKEN_RAG`, no Docker socket | Infra |

The authoritative copy is the RAG repo's
`docs/superpowers/plans/2026-11-21-rag-maitre-infra.md`.

**Order matters: do steps 1 and 2 BEFORE merging this repo's RAG change,
or the Deploy on `main` goes red: `make up`, `pull` and `config` fail
(`check-env`) until `RAG_DB_PASSWORD` and `RAG_S3_SECRET_KEY` are in the vault
and rendered. Run `make vault-env` in the checkout the Deploy uses
(`INFRA_CHECKOUT`).**

1. Database: `openssl rand -hex 24`, then
   `make vault-cli args="kv patch -mount=infra env RAG_DB_PASSWORD=... APP_DATABASES=<current list>,rag"`,
   `make vault-env`, `make provision-app app=rag`.
2. S3: `openssl rand -hex 24`, then
   `make vault-cli args="kv patch -mount=infra env RAG_S3_SECRET_KEY=..."`,
   `make vault-env`, `make s3-provision app=rag bucket=obsidian actions=Read,List`.
   Check that a write with this identity is refused.
3. LiteLLM key: `make litellm-provision` prints the `rag` key once.
4. The RAG's GitHub token: fine-grained, `Contents: Read` on the repos to index.
5. The deploy's secret, policy and token
   (`openbao/policies/rag-deploy.hcl`: `read` on `infra/data/rag` only):

   ```bash
   make vault-cli args="kv put -mount=infra rag RAG_DB_PASSWORD=<step 1> RAG_S3_SECRET_KEY=<step 2> RAG_LITELLM_CLE=sk-... RAG_GITHUB_JETON=github_pat_... RAG_JETON=$(openssl rand -hex 32) RAG_JETON_REINDEXER=$(openssl rand -hex 32) RAG_COFFRE_PREFIXE=<value of ORGANIZER_VAULT_PREFIX>"
   make vault-cli args="policy write rag-deploy -" < openbao/policies/rag-deploy.hcl
   make vault-cli args="token create -policy=rag-deploy -period=768h -orphan -display-name=rag-deploy -field=token"
   ```

   The token goes into the `BAO_TOKEN` secret of the RAG repo's `production`
   environment. Check its reach as for the Portail
   (`.../v1/infra/data/env` must answer 403).
6. Runner: the repo github.com/nicolaslallier/RAG exists (private). Add a
   PAT for it to `.runner.env` by hand (`GH_RUNNER_TOKEN_RAG=...`), or run
   `make runners-env FORCE=1`, which asks for all seven PATs again. Then
   `make runners-up`, `make runners-status`. Until that token is there,
   `make runners-up` and `runners-pull` fail by name; the six runners already
   up are not touched. `runner-rag` mounts `certs/infra-ca.crt` at
   `/etc/rag/infra-ca.crt`.
7. MCP, once the RAG is deployed and
   `curl -s -o /dev/null -w '%{http_code}' -X POST http://192.168.1.130:8000/mcp`
   answers `401` from the homelab host. **Before merging this repo's RAG MCP
   change** (`make up` fails on the `:?` until the key is rendered):

   ```bash
   make vault-cli args="kv patch -mount=infra env RAG_MCP_TOKEN=<value of RAG_JETON in infra/rag>"
   make vault-env
   ```

   Then merge, and `make up stack=platform`. Check, with the `nicolas-admin`
   key: the tools list shows the seven `rag-...` tools and a `rag_chercher` call
   returns passages; the same call with an `apps` key is refused (403). In
   LiteLLM's logs the MCP semantic tool filter rebuilds without error
   (`MCP Semantic Tool Filter enabled`, never `Failed to initialize`).

**Values kept twice, both copies must match**: `RAG_DB_PASSWORD` and
`RAG_S3_SECRET_KEY` in `infra/env` (read by `make provision-app` and
`make s3-provision`) and in `infra/rag` (the RAG deploy); and
`RAG_MCP_TOKEN` (`infra/env`, read by LiteLLM) = `RAG_JETON` (`infra/rag`).
Rotate `RAG_DB_PASSWORD`: patch both, `make vault-env`,
`make provision-app app=rag`, redeploy the RAG. Rotate `RAG_S3_SECRET_KEY`:
`make s3-provision app=rag bucket=obsidian actions=Read,List` (it rotates),
copy the new value into `infra/rag`, redeploy the RAG. Rotate `RAG_JETON`:
new value in `infra/rag` and the same in `RAG_MCP_TOKEN` (`infra/env`),
`make vault-env`, redeploy the RAG and `make up stack=platform`, or LiteLLM loses
the RAG tools.

### Jarvis login (Keycloak + oauth2-proxy)

`https://jarvis.famillelallier.net` requires a Keycloak login (every other app listed
above is unauthenticated at the NGINX layer). After `make up`:

1. In the Keycloak admin console, open the `jarvis` realm → **Clients** →
   `jarvis` → **Credentials** tab, copy the client secret into
   `JARVIS_OAUTH_CLIENT_SECRET` in `.env`, then
   `docker compose up -d oauth2-proxy` to pick it up.
2. Still in the `jarvis` realm, **Users** → **Add user**, and set a
   password on that user's **Credentials** tab. This is the one homelab
   account that can log in — nothing in this repo creates it for you (see
   `keycloak/realm-import/jarvis-realm.json` / CLAUDE.md for why).

Set `JARVIS_OAUTH_COOKIE_SECRET` in `.env` before first boot (`openssl
rand -base64 32 | tr -- '+/' '-_'`) — unlike the client secret,
oauth2-proxy needs this at startup, not after, and `docker-compose.yml`
fails the compose parse outright if it is unset. It must be 16, 24 or 32
bytes, raw or **base64url**; anything else and oauth2-proxy exits on
`invalid configuration`, which is why `make check-env` checks it.

That `tr` is the whole reason the recipe is not just `openssl rand -base64
32`. oauth2-proxy decodes the key with the URL-safe base64 alphabet only
and quietly keeps the raw string when the decode fails, so a standard-base64
key — one containing a `+` or a `/`, which is roughly three out of four —
is read as a 44-byte key and the container dies on:

```
cookie_secret must be 16, 24, or 32 bytes to create an AES cipher, but is 44 bytes
```

An existing key hit by this keeps its entropy; only its spelling is wrong.
Convert it in place rather than generating a new one (which would log
everyone out): `printf '%s\n' "$JARVIS_OAUTH_COOKIE_SECRET" | tr -- '+/' '-_'`. Until step 1 is done,
`oauth2-proxy` crash-loops on `missing setting: client-secret` — expected
on a first deploy, and `make check-env` warns about it rather than
blocking.

Note this only gates the frontend page itself; the Jarvis backend
API/WebSocket are reached by the browser directly at their own published
port, not through this vhost — see the "Jarvis: Keycloak login gate"
section in [CLAUDE.md](CLAUDE.md) for the full explanation and what to
verify manually.

### Obsidian vaults in S3

The bucket `obsidian` (versioned) and its identity `obsidian` stay after the
browser Obsidian was retired: devices sync a vault into it with the Remotely
Save plugin, and `organize-inbox` sorts its `Inbox/`. One-time setup: set
`OBSIDIAN_S3_SECRET_KEY` in `.env` (`openssl rand -hex 24`), `make vault-seed`,
then `make s3-provision app=obsidian versioned=1`. Remotely Save settings →
**S3 or compatible**: endpoint `https://s3.infra.famillelallier.net`, region
`us-east-1`, access key `obsidian`, your `OBSIDIAN_S3_SECRET_KEY`, bucket
`obsidian`, **Path Style**, Bypass CORS on.

### S3 credentials for humans (STS)

Members of the `infra` realm groups `s3-readonly` / `s3-readwrite` /
`s3-admin` get temporary keys (1 h) instead of a static one:

```bash
KC=https://keycloak.famillelallier.net/realms/infra/protocol/openid-connect
curl -s -d client_id=s3-sts "$KC/auth/device"          # open verification_uri_complete, log in
curl -s -d client_id=s3-sts -d grant_type=urn:ietf:params:oauth:grant-type:device_code \
  -d device_code=<device_code> "$KC/token"              # -> access_token
aws sts assume-role-with-web-identity --endpoint-url https://s3.infra.famillelallier.net \
  --role-arn arn:aws:iam::role/S3ReadOnlyRole --role-session-name "$USER" \
  --web-identity-token <access_token>                   # -> export the three keys it returns
```

Use `S3WriteRole` / `S3AdminRole` for the other groups; each role's trust
policy in the `seaweedfs-iam` config (`docker-compose.data.yml`) requires both the `infra` issuer and a
matching `groups` claim (`s3-admin` → `S3AdminRole` and below,
`s3-readwrite` → `S3WriteRole` and `S3ReadOnlyRole`, `s3-readonly` →
`S3ReadOnlyRole` only), so a user in no group, or asking for a role above
their group, is refused.

### EA login

Unlike Jarvis, `https://ea.infra.famillelallier.net` has no oauth2-proxy
gate: the EA API and its `/mcp` verify the token themselves, so
`nginx/conf.d/ea.conf` is unchanged. After `make up` with
`keycloak/realm-import/ea-realm.json` in place:

1. In the `ea` realm, **Users** → **Add user** for each human, then give
   editors the realm role `ea-editor` on that user's **Role mapping** tab
   (reading the catalogue needs no role), and approvers the realm role
   `ea-approver` (approving, rejecting, locking, publishing a package). The
   second does not imply the first: someone who approves and edits needs
   both. `make keycloak-ea-approver user=<username>` creates `ea-approver`
   on a realm that predates it and grants it (idempotent; no `user=` lists
   the `ea-editor` holders).
2. **Clients** → `ea-pipelines` → **Credentials**, copy the client secret
   into EA's `pipelines/.env` as `PIPELINES_EA_CLIENT_SECRET`.
3. **Do not add LAN origins to `ea-spa`.** A plain-http LAN origin such as
   `http://192.168.x.y:5173` cannot log in whatever its redirect URIs say:
   the SPA builds PKCE with `crypto.subtle`, which browsers only expose in a
   secure context. Open the Vite dev server as `http://localhost:5173` —
   from another machine through
   `ssh -L 5173:127.0.0.1:5173 -L 8000:127.0.0.1:8000 <host>` — or use the
   https vhost; both are already among `ea-spa`'s exact redirect URIs (EA
   `docs/adr/0032`).

`ea-mcp`'s one redirect URI (`http://localhost:33418/callback`) follows
EA's `.mcp.json` `callbackPort` for the Claude Code MCP OAuth flow — change
one and the other stops working.

`--import-realm` only seeds a realm that doesn't exist yet (see "Keycloak
admin bootstrap" below); changing `ea-realm.json` later means repeating the
edit in the live realm through the console.

### Homelab inventory (for EA)

`https://inventaire.infra.famillelallier.net/v1/inventory` is a read-only,
sanitised JSON of what Portainer runs, for EA's `decouvrir-homelab` flow,
behind a bearer token (CLAUDE.md "The homelab inventory": why a container
holds a Portainer key, and what bounds it). Once, in this order:

1. **Portainer**: Settings → Users → add `inventaire` (administrator: CE has
   no read-only role). Log in as `inventaire`, My account → Access tokens →
   add `homelab-inventory`; copy the token. Never reuse `.portainer.env`'s key.
2. **OpenBao** (values from stdin, never on a command line):

   ```bash
   read -rs PORTAINER_KEY   # paste the inventaire token
   printf '{"PORTAINER_API_KEY":"%s","HOMELAB_INVENTORY_TOKEN":"%s"}' "$PORTAINER_KEY" "$(openssl rand -hex 32)" \
     | scripts/vault-cli.sh kv put -mount=infra homelab-inventory -
   unset PORTAINER_KEY
   # EA's worker presents the same token: copy it to infra/ea. `kv patch` needs infra/ea to
   # exist already (EA's step A1 creates it); `kv put` there would replace every key it holds.
   scripts/vault-cli.sh kv get -field=HOMELAB_INVENTORY_TOKEN -mount=infra homelab-inventory \
     | jq -Rc '{PIPELINES_INVENTORY_TOKEN: .}' | scripts/vault-cli.sh kv patch -mount=infra ea -
   ```

3. **Merge** the PR that adds `inventory/`. CI's `make up` redeploys `infra`
   (the vhost answers 502 until the container exists) and builds
   `infra-homelab-inventory:1` (its `app-images` step). Then, from the Mac's
   `~/Code/Infra` (on `main`, at `origin/main`, with `.openbao.env`; no `.env`
   needed: make talks to the laptop over `DOCKER_HOST=ssh://this@192.168.1.252`
   and writes into the laptop's checkout) -- or the same commands from the
   laptop's WSL checkout:

   ```bash
   # EA's deploy policy: do NOT write it here. The file no longer grants infra/env, so
   # writing it before EA's deploy reads infra/ea breaks EA deploys: follow "EA deploy token" below.
   make app-images      # no-op if CI already built infra-homelab-inventory:1
   make inventory-env   # .portainer-inventory.env, on the daemon's checkout
   make inventory-up    # starts homelab-inventory; Portainer is not restarted
   ```

4. **Check**: `curl -s --cacert certs/infra-ca.crt -H "Authorization: Bearer $TOKEN"
   https://inventaire.infra.famillelallier.net/v1/inventory | jq '.environments[] | {name,status,n:(.services|length)}'`,
   and `grep -c PASSWORD` on the same answer prints 0. Without the token: 401;
   a `POST`: 405; any other path: 404.

### EA deploy token: no access to `infra/env`

`ea-deploy` reads `infra/ea` only (the EA repo is public; `infra/env` holds every secret of
the stack). Once, in this order (values from stdin, never on a command line):

1. **Copy the three keys** from `infra/env` into `infra/ea` (`kv patch` keeps the other keys;
   `infra/ea` must already exist, `kv patch` fails on a missing secret; `pipefail` stops at the first error):

   ```bash
   set -o pipefail
   for K in EA_DB_PASSWORD EA_S3_SECRET_KEY EA_DIGEST_S3_SECRET_KEY; do
     scripts/vault-cli.sh kv get -field="$K" -mount=infra env \
       | jq -Rc --arg k "$K" '{($k): .}' | scripts/vault-cli.sh kv patch -mount=infra ea - \
       || { echo "failed on $K" >&2; break; }
   done
   ```

2. **EA repo**: a PR making its deploy read those three keys from `infra/ea`; merge it
   **before** step 3 (the old token still works until then).
3. **Write the policy** (after this change is on `main`). A policy change applies to tokens
   already issued, so this alone cuts the old token off `infra/env`:

   ```bash
   scripts/vault-cli.sh policy read ea-deploy   # compare with the live one first
   make vault-cli args="policy write ea-deploy -" < openbao/policies/ea-deploy.hcl
   ```

4. **Rotate the token** (matters if the old one may have leaked): create a new one
   (`make vault-cli args="token create -policy=ea-deploy -period=768h -orphan -display-name=ea-deploy -field=token"`),
   update the EA repo's `BAO_TOKEN` secret, then revoke the old one
   (`make vault-cli args="token revoke -accessor <accessor>"`). Find its accessor with
   `make vault-cli args="list auth/token/accessors"`, then
   `make vault-cli args="token lookup -accessor <a>"` on each until `policies` shows `ea-deploy`
   (and the display name is the old token's, not the new one).
5. **Check** (read the new token silently):

   ```bash
   read -rs T
   for P in env ea; do curl -sS -o /dev/null -w "$P %{http_code}\n" --cacert certs/infra-ca.crt \
     -H "X-Vault-Token: $T" https://vault.infra.famillelallier.net/v1/infra/data/$P; done
   unset T   # expect: env 403, ea 200
   ```

### Keycloak admin bootstrap

`KEYCLOAK_ADMIN` / `KEYCLOAK_ADMIN_PASSWORD` in `.env` only take effect on
Keycloak's very first boot against an empty `keycloak` database (same
caveat as `PGADMIN_EMAIL`/`PGADMIN_PASSWORD` above) — changing them later
in `.env` does nothing to an already-provisioned admin user. Change the
password from inside the admin console instead.

## LiteLLM: teams and budgets

`litellm/teams.yaml` declares five teams (`admin`, `famille`, `apps`,
`dev-sessions`, `agents`), their users, their virtual keys and a 200 CAD/month cap in all
(`admin` is the 29 CAD reserve; the other caps are 30, 70, 70 and 1, `agents` being the A2A
agents' own keys, local models only). Cloud models
are opt-in per team through its `models:` list. The file is in CAD; LiteLLM
counts in USD, so it holds one `cad_to_usd` factor, and
`litellm_settings.max_budget` in `litellm/config.yaml` is the same cap in USD
(`make test` fails if the two disagree).

First run, once:

1. Put the three provider keys in the vault:
   `make vault-cli args="kv patch -mount=infra env ANTHROPIC_API_KEY=... GEMINI_API_KEY=... OPENAI_API_KEY=..."`
   (or read each from stdin as for `BACKUPS_SMB_PASSWORD`), then `make vault-env`.
2. Merge, then `make up stack=platform`.
3. Check `cad_to_usd` in `teams.yaml` against today's rate; add the family under
   `users:` (and a key each if wanted).
4. `make litellm-provision`. It prints `alias<TAB>key` once, one line per new
   key: store them (vault `infra/apps/<name>`, or the app's Portainer env).
   Re-running creates no key; `make litellm-provision rotate=<alias>` replaces
   one. Objects in LiteLLM but not in the file (a key made by hand, such as
   `portail`) are reported as `drift` and left alone.

5. Before handing out keys, make one call on each `cloud-*` alias and check in
   the admin UI that its spend is above 0. A model id missing from LiteLLM's
   cost map is recorded at 0 $ and no cap ever trips.
6. Switch the clients (DarkAngel, Jarvis, devbox...) from the master key to
   their own key **soon**. As far as known (to verify on the live proxy), the
   master key is exempt from the budgets, so until then anything holding it can
   spend on the cloud models uncapped, and that spend likely counts against the
   global cap too. The hard limits set in each provider's console are the
   safety net meanwhile.

## LiteLLM: personal information toward the cloud

The `cloud_pii.gate` callback masks personal information only on requests that leave
for Anthropic, Google or OpenAI; the local Ollama models see the real data. A team is
recognised by its id (the alias, as set by `make litellm-provision`), never by what a
request says. The aliases that
count as local, and what is masked per team, are in `litellm/pii_policy.yaml`;
anything not listed local is masked, including a model added in the admin UI.
Toward a cloud model, images, files, audio and `second-brain` (`vector_store_ids`)
are refused with a 400, because Presidio only reads text, as is every endpoint the gate cannot read (moderations, files, batches...). A local request that
names a cloud alias among its own `fallbacks` is refused too, and no fallback saved
in the admin UI or on a key should ever lead from a local model to a cloud one: the
guardrail cannot see those.

Live checks after a deploy (`make up stack=platform`), with a key of the `famille`
team and one cloud alias (the stub-free equivalent of `scripts/test_cloud_pii.py`):

1. A local model with an email in the prompt: the model answers about the real
   address (nothing masked).
2. A cloud alias with an email and a name: the provider's request log or the
   LiteLLM spend log shows `<EMAIL_ADDRESS>` and `<PERSON>`.
3. An image to a cloud alias: HTTP 400 from `cloud-pii`.
4. `docker stop presidio-analyzer`, then a cloud request: HTTP 503; a local one
   still answers. Start it again.
5. To lift the `second-brain` refusal one day: send a cloud request with
   `vector_store_ids` after removing the check, and confirm an email inside a
   stored note arrives masked. Only then change `check_sendable` in
   `litellm/cloud_pii.py`.
6. `curl -X POST .../v1/messages/count_tokens` with a cloud alias answers from the
   local tokenizer; Gemini-native (`/v1beta/...`) and `/anthropic/...`-style routes
   answer 403 through nginx.

## LiteLLM: MCP tools

The `mcp` stack (`docker-compose.mcp.yml`) runs two MCP servers that only LiteLLM reaches: **Obsidian**
(read your notes: list, read, search; read-only) and **GitHub** (at the "propose" level: issues,
branches, file commits and pull requests; you merge). `litellm/mcp_policy.yaml` says who may call
what: Obsidian for `admin` and `apps`, GitHub for `admin`, nothing for `famille`, `dev-sessions` or the
master key. `merge_pull_request` is not available to anyone.

Setup, in this order:

1. **Before merging**, put the three secrets in the vault (a merge deploys, and `check-env` refuses a
   missing one): `OBSIDIAN_MCP_TOKEN` (`openssl rand -hex 32`), `OBSIDIAN_MCP_S3_SECRET_KEY`
   (`openssl rand -hex 24`) and `GITHUB_MCP_TOKEN`, then `make vault-env`.
2. **Create the GitHub token** as a *fine-grained* token (`github_pat_...`; `check-env` refuses a
   classic one), "Only select repositories", and choose only repos that have an active ruleset:

   ```bash
   for r in $(gh repo list nicolaslallier --limit 60 --json name,isArchived,isFork \
       --jq '.[]|select(.isArchived==false and .isFork==false)|.name'); do
     echo "$r $(gh api repos/nicolaslallier/$r/rulesets --jq '[.[]|select(.enforcement=="active")]|length' 2>/dev/null || echo '?')"
   done
   ```

   Today that means `Infra`, `Jarvis`, `Moria`, `Glee`. Leave out `AI`, `EA`, `DarkAngel` and
   `Heaven` (self-hosted runners, no ruleset yet) and private repos (a ruleset needs a paid plan).
   `Infra` is safe to include only because the nightly `pr-validation` flow now runs the PR's own
   scripts (`scripts/ci-fake-env.sh`, `check-env.sh`) in a sandbox container with no network, no
   environment, no Docker socket and a read-only clone (`_sandbox_kwargs` in
   `prefect/flows/pr_validation.py`): before that, a PR from the agent would have run as root on the
   host at 03:00 without any merge. Keep that sandbox if you touch the flow. Permissions: Contents, Issues and Pull requests read and
   write, Actions **read** (CI status and logs), Metadata read; **never** Administration, Workflows
   or Actions write. Before merging an agent's PR, look at its last commits: level 2 can also push
   onto an existing open PR branch.
3. **The read-only S3 identity:** `make s3-provision app=obsidian-mcp bucket=obsidian actions=Read,List`
   (it uses `OBSIDIAN_MCP_S3_SECRET_KEY`).
4. **Merge, then deploy** in this order: `make app-images` (builds `infra-mcp-obsidian:1` on the
   daemon from main), `make up stack=mcp`, `make up stack=platform`.
5. **Check, with the `nicolas-admin` key** (the master key has no MCP tool, so the UI test page does
   not work):
   - list the tools (`github-...` and `obsidian-...`), read a note, search a note;
   - open a PR from a test branch on a repo of the token;
   - with an `apps` key a GitHub tool is refused (403);
   - a file write to `main` is refused, and `merge_pull_request` is not in the list;
   - `curl` the tools list and confirm there is no `merge_pull_request`.

LiteLLM picks up an MCP server that came up after it without a restart. If `mcp-github` is
unreachable, read its logs in Portainer: the image is distroless (no shell). From its source
(`v1.12.2`), `http` listens on all interfaces by default and needs no server-side token; a tool name
in `--tools` that does not exist makes it refuse to start (the names are those of
`pkg/github/__toolsnaps__` at the tag; recheck them on every bump). Only LiteLLM's `/mcp` route and
the REST route `/mcp-rest/tools/call` run the team check.

## LiteLLM: memory, skills, agents

- **Memory** is LiteLLM's own `/v1/memory` (rows in the `litellm` database). Read from the 1.108.14
  source, not run live: a team key cannot reach it (it has no `allowed_routes` for `/v1/memory`,
  so it answers "Only proxy admin..."), and a key without a user, even once granted the route, can
  create a team row but not update or delete it. Today it is **admin-only**: the master key sees and
  rewrites every row of every team. Keys are globally unique across teams (a second team gets a 409
  on a key another team holds), so prefix them `<team>/<agent>/<subject>`, short values, never a
  secret. For real per-team or per-person memory: give the keys `allowed_routes: ["/v1/memory",
  "/v1/memory/*"]` and add the family under `users:` in `litellm/teams.yaml` (`users: []` today), then
  `make litellm-provision`; neither is done here, so check live before relying on it. LiteLLM does not
  read memory back into prompts; text an agent re-sends to a cloud model is masked by the gate.
- **Skills** (`/v1/skills`) answer 403 at `litellm.infra.famillelallier.net`. A container calling
  `litellm:4000` directly is not covered.
- **A2A agents** (`/a2a/...`, `/v1/a2a/...`) answer 403 at the vhost too, except
  `POST /v1/a2a/agent-test/message/send`. One agent is registered, `agent-test`
  (`agents/agent-test/`, in the `mcp` stack): it answers with `qwen3.8:27b-mlx` through LiteLLM with
  its own key (team `agents`, local models only). `cloud_pii.gate` lets only team `admin` call it
  (`agents:` in `litellm/mcp_policy.yaml`); the message is not masked, which is why only an agent
  on local models may be listed. Model `a2a/<name>` on `/v1/chat/completions` is 403 for everyone.
  "Team `admin` only" holds for the path through LiteLLM: any container on `infra-net` can post
  straight to `agent-test:8000` (local inference only, accepted). The card
  (`/a2a/agent-test/.well-known/agent-card.json`) stays readable by any valid key from `infra-net`
  (closed on the LAN); its content is harmless.
  To add an agent: `agents:` in `config.yaml` and in `mcp_policy.yaml`, and its own exact
  `location` in `nginx/conf.d/litellm.conf`.
- **`agent-musique`** (`agents/agent-musique/`, `mcp` stack), opened the same way at
  `POST /v1/a2a/agent-musique/message/send` (model `gemma4:26b-a4b-it-qat`), teams `admin` and `apps` (the Portail backend calls
  `http://litellm:4000` with its key `ai`). It helps with the record collection
  from the Obsidian vault in S3 (bucket `obsidian`, under `02 - Domaines/Loisirs/Musique/`):
  each message loads `Discographie.md` into the prompt, then at most 6 tool rounds (temperature 0)
  of `lire_disque`, `chercher`, `enregistrer_disque`; the answer separates "Dans ta collection"
  from "Connaissance générale (non vérifiée)", and the code itself appends `Sources : <paths>` from
  the notes actually read or written. It writes notes `Artiste - Titre (format).md` (name chosen by
  the code, frontmatter `type: disque`, `source: claude`), regenerates `Discographie.md` (generated,
  do not edit), never deletes, and refuses to update a note modified in the last
  `AGENT_MUSIQUE_QUIET_MINUTES` (10, Remotely Save). Its S3 identity `agent-musique` is
  `Read,Write,List` on the **whole** bucket (`provision-s3.sh` cannot scope a prefix): the folder
  limit is in the code (`cle_ecriture`), not in SeaweedFS. LiteLLM sends it `AGENT_MUSIQUE_TOKEN`
  as `X-Agent-Token` (`static_headers`); without it every route but `/health` is 401.

Setup of `agent-test` (once, on the host, in this order):

1. Before merging, from the branch: run the provisioning directly, since `make litellm-provision`
   runs `check-env`, which rejects a `.env` without the key this step creates:
   `set -a; . ./.env; set +a; uv run -q --no-project --with pyyaml python scripts/litellm_provision.py`
   (creates team `agents`, moves `admin` to 29 CAD, prints the `agent-test` key once).
2. `make vault-cli args="kv patch -mount=infra env AGENT_TEST_LITELLM_KEY=<key>"`, then
   `make vault-env`. The key must be in the vault **before the merge**: otherwise `check-env` in
   `make up` fails the whole Deploy.
3. Merge. The Deploy workflow builds `infra-agent-test:1` (`app-images` is a prerequisite of
   `make up`) and redeploys `mcp`, `platform` and `infra`.
4. `docker exec litellm python -c "import a2a"`: LiteLLM's A2A routes need a2a-sdk in its image.

Check, with the master key in `$M`, a key of the `apps` team in `$J` and
`URL=https://litellm.infra.famillelallier.net`:

```bash
curl -s -X PUT -H "Authorization: Bearer $M" -H 'Content-Type: application/json' \
  -d '{"value":"test","team_id":"apps"}' $URL/v1/memory/apps/jarvis/test   # written
curl -s -H "Authorization: Bearer $M" $URL/v1/memory                        # listed
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $J" $URL/v1/memory   # expect 401/403
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $J" $URL/v1/skills   # 403 from nginx
curl -s -X DELETE -H "Authorization: Bearer $M" $URL/v1/memory/apps/jarvis/test
```

`agent-test`, with a key of the `admin` team in `$A` (`nicolas-admin`):

```bash
MSG='{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"m1","role":"ROLE_USER","parts":[{"text":"Dis bonjour."}]}}}'
curl -s -H "Authorization: Bearer $A" -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d "$MSG" $URL/v1/a2a/agent-test/message/send                          # answered by qwen3.8
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $J" -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' -d "$MSG" $URL/v1/a2a/agent-test/message/send      # 403 (agent-policy): apps
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $A" \
  $URL/a2a/agent-test/.well-known/agent-card.json                        # 403 from nginx
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $A" -H 'Content-Type: application/json' \
  -d '{"model":"a2a/agent-test","messages":[{"role":"user","content":"x"}]}' $URL/v1/chat/completions  # 403
```

Setup of `agent-musique` (once, on the host, before merging, in this order):

1. `make vault-cli args="kv patch -mount=infra env AGENT_MUSIQUE_S3_SECRET_KEY=$(openssl rand -hex 24) AGENT_MUSIQUE_TOKEN=$(openssl rand -hex 32)"`,
   then `make vault-env`.
2. `./scripts/provision-s3.sh agent-musique obsidian 0 Read,Write,List` (identity `agent-musique`,
   whole bucket; directly, since `make s3-provision` runs `check-env`, which still lacks the key below).
3. From the branch (its `teams.yaml` has the new key; `main` does not yet):
   `set -a; . ./.env; set +a; uv run -q --no-project --with pyyaml python scripts/litellm_provision.py`
   (prints the `agent-musique` key once).
4. `make vault-cli args="kv patch -mount=infra env AGENT_MUSIQUE_LITELLM_KEY=<key>"`, then
   `make vault-env`. All three keys must be in the vault before the merge, or `check-env` fails the Deploy.
5. Merge. The Deploy builds `infra-agent-musique:3` and redeploys `mcp`, `platform` and `infra`.

Switching to `gemma4:26b-a4b-it-qat` (image `:3`): the Deploy does not update the teams' models.
After the merge, re-run `litellm_provision.py` as in step 3 (from `main` this time), or the
`agent-musique` key is refused on gemma4 and every message fails.

Check, with `$A`, `$J`, `$URL` as above:

```bash
MSG='{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"m1","role":"ROLE_USER","parts":[{"text":"Quels disques de Miles Davis ai-je ?"}]}}}'
curl -s -H "Authorization: Bearer $A" -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d "$MSG" $URL/v1/a2a/agent-musique/message/send                       # answer + "Sources : ..."
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $J" -H 'Content-Type: application/json' \
  -H 'A2A-Version: 1.0' -d "$MSG" $URL/v1/a2a/agent-musique/message/send   # 200: apps (the Portail) is allowed too
docker exec mcp-agent-musique-1 python3 -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/')" \
  2>&1 | grep -o 'HTTP Error 401'                                         # no token: 401
```

## Secrets (OpenBao)

`openbao` is the stack's vault — OpenBao, the MPL-licensed fork of
HashiCorp Vault (BUSL since Vault 1.15). Same KV v2 API, same `bao`/`vault`
CLI, so Vault's documentation and client libraries apply. It publishes no
host port: `https://vault.infra.famillelallier.net` through NGINX for the
UI, `http://openbao:8200` on `infra-net` for anything in the stack.

Bootstrap it once, after the stack is up:

```bash
make vault-init   # initialise; writes the root token to .openbao.env, mounts KV v2 at infra/ and ea/
make vault-seed   # copy this checkout's .env into infra/env
make vault-seed-ea  # copy ../EA/deploy/ea.env into ea/env
```

`make vault-init` is idempotent, so re-running it after a redeploy is
harmless. `make vault-oidc` adds Keycloak login (realm `infra`, members of group
`openbao-admin` get the `infra-admin` policy; sign in with method OIDC). Otherwise log in to the UI with the root token from `.openbao.env`, or use
the CLI without pasting it anywhere:

```bash
make vault-status                            # seal/init state
make vault-cli args="kv list infra/"
make vault-cli args="kv get -mount=infra env"
make vault-cli args="kv patch -mount=infra env S3_ADMIN_SECRET_KEY=new-value"
```

### Two files, and why they aren't in `.env`

| File | What it is |
|---|---|
| `openbao/seal.key` | 32 random bytes. Lets the vault unseal itself on restart, and is the only thing that can decrypt the `openbao-data` volume. Generated by `make seal-key` (which `make init` runs), gitignored, bind-mounted into the container. |
| `.openbao.env` | The root token and a break-glass recovery key, written by `make vault-init`. Gitignored; only the `vault-*` scripts read it. |

Neither belongs in `.env`, for the reason `PORTAINER_API_KEY` doesn't
either: `.env` is handed to containers wholesale (`postgres` `env_file`s
it) and shipped to Portainer as the stack env.

**Back `openbao/seal.key` up somewhere that is not this machine's disk.**
It never arrives with a `git pull`, and there is no recovering the vault
without it — the recovery key in `.openbao.env` regenerates a *root token*,
it does not unseal an auto-sealed vault. And be clear-eyed about what the
auto-unseal buys and costs: without it the vault would come back **sealed
after every `make up`** (every deploy force-recreates every container), and
with it, anyone holding that file plus the volume can decrypt the vault
offline.

### The `.env` round trip

Compose cannot read a vault — it interpolates `${FOO}` from the environment
it is handed, and that is `.env`. So `.env` does not go away; it becomes a
rendered artifact, and the vault becomes the record:

```bash
make vault-seed   # .env  -> infra/env   (after editing .env by hand)
make vault-env    # infra/env -> .env    (after editing in the vault)
make check-env && make up
```

`make vault-env` renders through `.env.example` as a template, so the
regenerated `.env` keeps every comment explaining what each setting is for
and passes `make check-env` by construction. A setting the vault doesn't
have keeps `.env.example`'s value and is reported rather than silently
blanked. The previous `.env` is kept as `.env.bak`.

Each variable is one field of the KV v2 secret `infra/env`, named exactly
as the variable is, so `kv get -field=POSTGRES_PASSWORD -mount=infra env`
does what it looks like. KV v2 keeps every version, so
`kv rollback -mount=infra -version=3 env` undoes a bad edit.

### Rendering at deploy time

The second line above is what `make up` (and `make pull`) now does for you.
It renders `.env` from the vault *before* checking it and deploying:

```
make up
 ├── check-docker     is this the right Docker daemon?
 ├── vault-render     authenticate, pull infra/env, write .env
 ├── check-env        is the file it just wrote deployable?
 └── portainer-stack.sh up
```

So after editing a secret in the vault, `make up` is the whole procedure —
nothing has to remember to re-render first, and a `.env` that has silently
drifted from the record cannot be deployed by accident. Nothing inside a
container learns about any of this: the secrets still arrive as the ordinary
Compose env they always did, rendered a moment earlier instead of edited by
hand months ago.

When there is **no vault to read**, it says so and deploys the `.env` already
in the checkout — `check-env` still has to accept it. That covers the two
cases where requiring the vault would be circular, since the vault is itself
a service of the stack being deployed:

- no `.openbao.env` yet (the bootstrap above hasn't run), or
- the `openbao` container isn't running (the stack is down — precisely when
  `make up` matters most).

A vault that *is* up but won't answer — sealed, or an expired token in
`.openbao.env` — **fails the deploy** instead. Quietly shipping last week's
secrets is the thing worth preventing.

`VAULT_RENDER=0 make up` turns the render off for an environment that has no
vault at all (CI, the cloud VM in `AGENTS.md`).

### What this does not do yet

The vault's only login is that root token: there's no Keycloak OIDC auth
method and no per-app policies. No app in this stack or in a sibling repo
reads its secrets from the vault — they all still get them from `.env` via
Compose. Prometheus scrapes it (job `openbao`), but there's no Grafana
dashboard for it. The audit trail goes to the container's stdout, so it
lands in Loki with everything else; query it in Grafana with
`{compose_service="openbao"}` (Alloy sets that label from the Compose
service name, which — unlike the container name — doesn't change with the
project name).

## DNS

`make hosts` (loopback `/etc/hosts` entries, one device at a time) still
works and is the simplest option if you only need this on the machine
running Docker, or don't want to touch router settings.

For LAN-wide resolution — so other devices (phones, laptops) also resolve
`*.infra.famillelallier.net`, `pgadmin.famillelallier.net`, and
`keycloak.famillelallier.net` without per-device `/etc/hosts` edits — this
stack also runs a `dns` service ([Technitium DNS
Server](https://technitium.com/dns/)). It answers authoritatively for
those names (the wildcard covers every `*.infra.famillelallier.net` app
automatically) and forwards every other query upstream to
`UPSTREAM_DNS`/`UPSTREAM_DNS_2` (Cloudflare by default), so it's safe to
use as your LAN's only DNS resolver.

To use it LAN-wide:

1. Set `LAN_IP` and `DNS_ADMIN_PASSWORD` in `.env` (a DHCP reservation for
   `LAN_IP` is strongly recommended, so it doesn't change on reboot).
2. `make up` — starts `dns` alongside the rest of the stack, listening on
   `${LAN_IP}:53` and its web console on `${LAN_IP}:5380`.
3. `make dns-provision` — creates the `infra.famillelallier.net`,
   `pgadmin.famillelallier.net`, and `keycloak.famillelallier.net`
   zones/records via Technitium's API. Safe to re-run.
4. Point your router's DHCP DNS server setting at `LAN_IP` (a manual,
   router-specific step this repo can't automate — same treatment as
   trusting the local CA in `gen-certs.sh`). Devices may need to reconnect
   or renew their DHCP lease to pick it up.
5. `make dns-check` (or `./scripts/dns-check.sh <LAN_IP>` from another
   machine) to confirm it's answering.

The admin console lives at `http://<LAN_IP>:5380` — it's plain HTTP on the
LAN by default (password-protected via `DNS_ADMIN_PASSWORD`). Set
`DNS_SERVER_WEB_SERVICE_ENABLE_HTTPS=true` in the `dns` service's
environment if you want to encrypt that session too.

### Rotating the CA

`scripts/gen-certs.sh` (openssl path) mints a CA with
`basicConstraints=critical,CA:TRUE`, `keyUsage=critical,keyCertSign,cRLSign`
and a `subjectKeyIdentifier`, and a leaf with `serverAuth` and an
`authorityKeyIdentifier`. A CA minted before that has no `keyUsage`, and
Python 3.13+ (strict X.509 verification by default) refuses it with
`CA cert does not include key usage extension`: `make litellm-provision` and
any Python 3.13 client of `*.infra.famillelallier.net` fail TLS. Until the CA
is rotated, run them under Python 3.12 (`uv run --python 3.12 ...`).
`openssl verify -x509_strict -CAfile certs/infra-ca.crt certs/infra.crt`
says which CA a checkout holds.

`--force` keeps an existing CA, so rotating is deliberate. Owner steps, in
order (every device that trusts the old CA stops trusting the site until
step 4 is done on it):

1. On the deploy host's checkout (laptop WSL, `/mnt/c/Users/nicol/OpenCode/Infra`):
   `rm certs/infra-ca.*`, then `./scripts/gen-certs.sh --force`.
2. Redeploy nginx: `make up stack=infra`.
3. `make runners-up` (the `ai` and `ea` runners bind-mount
   `certs/infra-ca.crt` as `/etc/<label>/infra-ca.crt`; a single-file mount
   only sees the new file when the container is recreated), and
   `make vault-oidc` (OpenBao keeps a copy of the CA in its OIDC config).
4. On each Mac: copy the new `certs/infra-ca.crt` over, remove the old
   "Infra Local Dev CA" from the System keychain, then run the
   `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain infra-ca.crt`
   step the script prints. On each phone: install and trust the new profile.
5. Replace the other copies of `infra-ca.crt`: devbox `ca_cert` (and
   `[llm]`'s) in each machine's CLI `config.toml`, and any app or client
   configured with a CA file.

## Common commands

Run `make` / `make help` for the full list. Notable targets:

| Command | What it does |
|---|---|
| `make docker-start` / `make docker-stop` | Launch / quit Docker Desktop (see "Runtime" above) |
| `make up` / `make down` | Deploy-or-redeploy / stop the stack **via Portainer** (Git `main`; `up` renders `.env` from the vault, then checks it, Docker Desktop, and that this checkout is at `origin/main`; every `up` recreates every container — brief outage expected) |
| `make logs` / `make logs s=nginx` | Tail logs (all services, or one via `s=`) |
| `make ps` / `make status` | Show service status |
| `make restart` / `make restart s=keycloak` | Restart services (all, or one via `s=`) |
| `make shell s=postgres` | Open a shell in a service |
| `make psql` | Open a psql shell as the superuser |
| `make portainer-up` / `make portainer-down` | Start / stop Portainer (its own compose project, `docker-compose.portainer.yml`) |
| `make portainer-restart` / `make portainer-logs` | Restart Portainer / tail its logs |
| `make inventory-env` / `make inventory-up` | Render the homelab inventory's key file from OpenBao `infra/homelab-inventory` / (re)create `homelab-inventory` alone (CLAUDE.md "The homelab inventory") |
| `make runners-up` / `-pull` / `-restart` / `-down` | Redeploy / re-pull and redeploy / redeploy / stop the `runners` Portainer stack (seven self-hosted runners, `docker-compose.runners.yml`). All recreate every runner and refuse while a job runs (`FORCE=1` overrides) |
| `make runners-logs` | Tail the seven runners' logs (on the Docker host) |
| `make runners-status` | Per repo: running here, and registered at GitHub with its label? |
| `make runners-env` | Write `.runner.env` from seven per-repo PATs, checking each first (`FORCE=1` replaces it) |
| `make pull` | Redeploy via Portainer, re-pulling images (same preflight as `make up`) |
| `make config` | Validate `docker-compose.yml` + `.env` |
| `make check-env` | Check `.env` on its own: settings missing since `.env.example` grew, placeholders, unusable oauth2-proxy cookie keys, a `LAN_IP` the Docker host doesn't own, a missing `openbao/seal.key` |
| `make provision-app app=<name>` | Add/update an app's database/role (and `vector` extension) on an **already-running** cluster |
| `make rabbitmq-provision app=<name>` | Create/update an app's RabbitMQ vhost + user (`<APP>_AMQP_PASSWORD` from `.env`; no tags, permissions on its own vhost only) on the **running** broker |
| `make provision-monitoring-role` | Create/update the postgres-exporter `monitoring` role |
| `make provision-grafana-litellm` | Create/update Grafana's read-only `grafana_litellm` role on LiteLLM's spend log (re-run after a LiteLLM upgrade recreates the table) |
| `make certs` / `make certs FORCE=1` | Generate certs (or regenerate with `FORCE=1`) |
| `make seal-key` | Generate OpenBao's auto-unseal key (`FORCE=1` replaces it — destroys an existing vault) |
| `make vault-init` | Initialise the vault: root token → `.openbao.env`, KV v2 at `infra/` and `ea/` (idempotent) |
| `make vault-seed` / `make vault-env` | Copy `.env` into the vault / regenerate `.env` from it (old one → `.env.bak`) |
| `make vault-render` | Render `.env` from the vault the way `make up` does — skipping, with a notice, when there is no vault to read (`VAULT_RENDER=0` skips it outright) |
| `make vault-status` / `make vault-cli args="..."` | Seal/init state / run any `bao` command against the vault |
| `make dns-provision` | Create/update the DNS zones & records the `dns` service serves |
| `make dns-check` | Query the `dns` service to confirm it's answering correctly |
| `make migrate-volumes` / `make migrate-volumes DRY=1` | Copy the stack's volumes off the old Colima VM (`DRY=1` previews) |
| `make clean CONFIRM=1` | Delete the Portainer stack and its volumes (destructive; keeps Portainer, `infra-net` and `certs/`) |

## Monitoring

The LGTM stack (Grafana + Prometheus + Loki + Tempo + Alloy) plus
exporters (cAdvisor, node-exporter, postgres-exporter, nginx-exporter) runs
on `infra-net`. Only Grafana is browser-facing, at
`https://grafana.infra.famillelallier.net` (admin password =
`GRAFANA_ADMIN_PASSWORD`). Grafana runs on the Mac mini (its own
`grafana` stack); Prometheus, Loki, Tempo, Alloy, and exporters stay on the
homelab with no host `ports:`, and NGINX relays their query APIs to Grafana
on the LAN (`nginx/conf.d/monitoring-lan.conf`).

What you get:

- **Metrics** — host (node-exporter), containers (cAdvisor), Postgres,
  NGINX (`stub_status` on an internal `:8080`), Keycloak (`:9000/metrics`),
  SeaweedFS (`s3:9324/metrics`), RabbitMQ (`:15692/metrics`), Alloy, Windows machines
  (windows_exporter, job `windows` — see below), Macs (node_exporter's darwin
  build plus a GPU sampler, job `macos` — see below), and sibling apps that
  expose `/metrics`
  (Jarvis API at `jarvis-api:8000`, scraped as job `jarvis`)
- **Logs** — Alloy reads every container's stdout/stderr via the Docker
  socket (this stack and sibling Compose projects on the same host) and
  ships them to Loki
- **Traces** — NGINX starts a trace for every request and returns its id
  in the `X-Trace-Id` response header; Keycloak continues it. To follow one
  request: `curl -skI https://<host>/... | grep -i x-trace-id`, then
  Grafana → Explore → Tempo → paste the id (the span's "Logs for this
  span" shows every container's log lines carrying it). Alloy accepts OTLP
  on `alloy:4317` (gRPC) / `alloy:4318` (HTTP); sibling apps on `infra-net`
  should export there and honour the incoming `traceparent` header to join
  the same trace

Provisioned dashboards (Grafana → Dashboards): **Infra overview**,
**PostgreSQL** (`uid: postgresql`: every PostgreSQL of the house, picked by
the `cluster` label, `infra` or `rag`; connections, activity, storage, locks,
checkpoints, container, per-table stats of the DSN's database, Infra logs),
**Application logs**, **Jarvis** (`uid: jarvis-overview`) covering
API HTTP metrics, containers, the `jarvis` Postgres DB, Loki logs and
Tempo traces, **Windows machines** (`uid: windows-hosts`), **macOS
machines** (`uid: macos-hosts`), and **LiteLLM** (`uid: litellm-overview`) charts requests,
failures, latency, tokens, cost, cache hits and MCP tool calls per model and
team from LiteLLM's spend log (LiteLLM exposes no `/metrics`), through the
Postgres datasource `litellm-db`: role `grafana_litellm` may `SELECT` an
allowlist of `"LiteLLM_SpendLogs"` columns only, never prompts, responses,
metadata, keys or client addresses (`make provision-grafana-litellm`).
It also carries two collapsed rows, **Agents** (DarkAngel, Jarvis, EA,
LibreChat containers up, restarts and OOM kills, log errors, HTTP traffic)
and **Flows Prefect** (flow-run outcomes), which the model/team variables do
not filter. Their container selectors are cAdvisor name regexes without a
`job=` matcher on purpose, so an agent counts on the homelab and on the
Colima VM alike; their log panels only see the homelab (Alloy reads that
Docker socket alone).

### Windows machines

**Windows machines** (`uid: windows-hosts`) charts the LAN's Windows hosts —
CPU, memory and commit charge, volumes, disk and network I/O, uptime, and
auto-start services that are not running. The **Machine** picker at the top
filters every panel; leave it on *All* for the fleet.

It is fed by [windows_exporter][we] running **on each Windows machine**, not
by anything in this stack. That is the one place the single-ingress rule does
not reach: the exporter lives on a host we don't deploy to, so it is scraped
over the LAN rather than fronted by NGINX.

[we]: https://github.com/prometheus-community/windows_exporter/releases

Per machine, in an **Administrator** PowerShell — take the current
`windows_exporter-<version>-amd64.msi` from the releases page above:

```powershell
msiexec /i windows_exporter-<version>-amd64.msi /qn `
  ENABLED_COLLECTORS="cpu,logical_disk,memory,net,os,service,system" `
  LISTEN_PORT=9182

# Only if the installer did not add its own inbound rule (check first with
# `Get-NetFirewallRule -DisplayName 'windows_exporter*'`) -- New-NetFirewallRule
# happily creates a duplicate.
New-NetFirewallRule -DisplayName "windows_exporter" -Direction Inbound `
  -Protocol TCP -LocalPort 9182 -Action Allow

Invoke-RestMethod http://localhost:9182/metrics | Select-Object -First 5
```

On a windows_exporter older than v0.30, add `cs` to `ENABLED_COLLECTORS`:
total physical memory lived there before the `memory` collector gained it.
The dashboard reads whichever of the two exists, so a fleet running mixed
versions charts whole.

Then list the machine in
[`monitoring/prometheus/targets/windows.yml`](monitoring/prometheus/targets/windows.yml)
— one entry per host, `hostname` optional and cosmetic (it becomes the
`instance` label, so panels name the machine instead of an IP):

```yaml
- targets: ["192.168.2.20:9182"]
  labels:
    hostname: desk-nicolas
```

Prometheus re-reads that file every 30s, so a new machine appears without a
restart — but it is bind-mounted from this checkout, so commit and push
before the next `make up` (the drift guard refuses untracked files anyway).
Confirm with Prometheus → Status → Targets, or the dashboard's *Machines*
tile.

Two things to know about the machine **this stack runs on**: it is scraped at
its LAN address, `192.168.1.252:9182` (`host.docker.internal` no longer
resolves from the Prometheus container), and
its firewall rule has to cover the Docker/WSL virtual adapter, not just the
LAN one. It is also the one machine node-exporter and cAdvisor already
report on — but they see Docker Desktop's Linux VM, so windows_exporter is
what actually describes the hardware.

The `service` collector enumerates every service on the box, which is a few
hundred series per machine. If that is more than you want to store, narrow it
with `EXTRA_FLAGS="--collector.service.include=..."`; the *Auto-start services
that are not running* panel then only covers the services you named.

### macOS machines

**macOS machines** (`uid: macos-hosts`) charts the LAN's Macs — CPU and load,
memory the way Activity Monitor counts it, swap and paging, volumes, disk and
network I/O, GPU, uptime, and battery. The **Mac** picker at the top filters
every panel; leave it on *All* for the fleet.

It is fed by [node_exporter][ne]'s **darwin build, running on each Mac** — not
by the `node-exporter` container in this stack, which sees Docker Desktop's
Linux VM. Same exception to the single-ingress rule as the Windows job: the
exporter lives on a host we don't deploy to, so it is scraped over the LAN
rather than fronted by NGINX.

[ne]: https://github.com/prometheus/node_exporter

Per Mac:

```bash
brew install node_exporter
brew services start node_exporter     # listens on :9100, comes back at login

curl -s localhost:9100/metrics | head -5
```

macOS prompts once to allow incoming connections the first time a LAN machine
scrapes it; accept, or the target flaps between `up` and `down`. The default
collector set on darwin already covers everything this dashboard reads —
`cpu`, `meminfo`, `filesystem`, `diskstats`, `netdev`, `loadavg`, `boottime`,
`uname` and `powersupplyclass` — so there is nothing to enable.

Then list the Mac in
[`monitoring/prometheus/targets/macos.yml`](monitoring/prometheus/targets/macos.yml),
same shape as the Windows list (`hostname` optional, cosmetic, becomes the
`instance` label):

```yaml
- targets: ["192.168.2.30:9100"]
  labels:
    hostname: macbook-nicolas
```

Every Mac — including one that hosts a Docker stack — is listed by its LAN
address, with a DHCP reservation, never as `host.docker.internal` (that name is
the Docker host, which is the Windows laptop; see the rule in `CLAUDE.md`).
The container-side jobs (`node` for this stack, `colima-*` for a Mac's Colima
VM) describe a Linux VM, not the hardware — this dashboard is the one that
describes the Mac itself.

Three things about the queries, all of which bite anyone adapting a
Linux-shaped dashboard:

- **The `node` and `macos` jobs share the `node_*` metric namespace.** Every
  panel here pins `job="macos"`; drop that and the Docker Desktop VM is
  averaged into the Mac's numbers.
- **darwin spells the network counters differently.** It exports
  `node_network_receive_errors_total` and `node_network_receive_dropped_total`
  where Linux says `_errs_` and `_drop_`, and has no transmit-dropped counter
  at all. The *Errors and drops / s* panel matches both spellings by
  `__name__` regex so it charts on either.
- **Memory used is wired + app + compressed**, over `hw.memsize` —
  `node_memory_inactive_bytes` and `node_memory_purgeable_bytes` are
  reclaimable, and counting them as used makes every Mac look permanently
  full. Likewise on disk: `node_filesystem_purgeable_bytes` is space Finder
  already counts as free, which is why a volume can read 95% used and not
  actually be out of room.

On an APFS Mac, `/` and `/System/Volumes/Data` share one container and report
identical numbers (`/` being the read-only system snapshot), so both appear in
*Volume used %*. The helper volumes (`Preboot`, `VM`, `Update`, `xarts`,
`iSCPreboot`, `Hardware`) are filtered out. `/Volumes/Docker` — the external
disk Docker Desktop's disk image lives on, per *The disk image must live on
the external volume* in CLAUDE.md — does show up, which makes this dashboard
the place that notices it filling before the daemon does.

Battery panels are empty on a desktop Mac: IOKit has no power source to
report. That is the expected reading, not a broken scrape.

#### GPU panels

The **GPU** row — busy %, GPU memory, renderer/tiler split, and a table of the
accelerators found — needs one extra step per Mac, because **node_exporter's
darwin build has no GPU collector**. Not disabled: absent. There is no
`node_*` GPU metric on macOS and no flag that produces one, so the numbers
have to come from somewhere else.

They come from IOKit, read with `ioreg` — which needs no root, unlike
`powermetrics` — by [`scripts/macos-gpu-textfile.sh`](scripts/macos-gpu-textfile.sh),
and are handed to node_exporter's **textfile collector** rather than to a
second exporter on a second port. That keeps them on the same `job="macos"`
scrape as everything else on the dashboard, so they carry the same `instance`
label, answer to the same **Mac** picker, and need no new Prometheus job, no
new targets file and no second firewall prompt.

Per Mac, from a checkout of this repo:

```bash
./scripts/install-macos-gpu-exporter.sh

curl -s http://localhost:9100/metrics | grep '^macos_gpu'
```

That installs two launchd agents under `~/Library/LaunchAgents` (no sudo): one
runs the sampler every 15s, the other runs node_exporter itself with
`--collector.textfile.directory`. The second one **replaces
`brew services start node_exporter`**, and the installer stops the brew
service so the two cannot fight over `:9100`. It has to: node_exporter takes
that directory only as a command-line flag, and `brew services` runs the
binary with no arguments and regenerates its plist on every restart, so an
edited Homebrew plist does not survive. Same binary, same port, same default
collectors, one added flag. To go back:

```bash
./scripts/install-macos-gpu-exporter.sh --uninstall
brew services start node_exporter     # GPU panels go empty, everything else stays
```

What the panels read:

| metric | |
|---|---|
| `macos_gpu_utilization_ratio` | IOKit *Device Utilization*, 0–1 — the headline busy figure |
| `macos_gpu_renderer_utilization_ratio` / `macos_gpu_tiler_utilization_ratio` | the two engines behind it; **tiler is Apple silicon only** |
| `macos_gpu_memory_in_use_bytes` / `macos_gpu_memory_allocated_bytes` | on Apple silicon this is unified memory, already counted in the Memory panels — not extra RAM |
| `macos_gpu_info` | registry name, IOKit class, and model (empty on Intel, where the property is raw hex and is left undecoded) |
| `macos_gpu_accelerators` | how many GPUs `ioreg` found; `0` means the sampler ran and saw nothing |

Three things worth knowing:

- **These are point samples, not rates.** Every other panel on this dashboard
  averages a counter over the scrape window; `ioreg` reports an instantaneous
  gauge, so the GPU panels have the sampler's 15s resolution and a burst
  shorter than that can fall between two samples. Raise the cadence with
  `SAMPLE_INTERVAL=5 ./scripts/install-macos-gpu-exporter.sh` if that matters.
- **The launchd agent points at the script's path in your checkout**, so a
  `git pull` updates it in place — but moving or deleting the checkout breaks
  the agent. Re-run the installer after moving it.
- **A silent sampler looks exactly like an idle GPU**, since both are "no
  recent data". `time() - node_textfile_mtime_seconds{job="macos"}` is the
  distinguishing query: if it climbs past a minute, the agent has stopped
  (`launchctl list | grep famillelallier`, and
  `$(brew --prefix)/var/log/macos-gpu-textfile.err.log`).

The IOKit key spelling is not stable across macOS releases and GPU families —
the same counter appears as `"Device Utilization %"` and as
`"device utilization"` — so the sampler matches both, case-insensitively.
Don't "simplify" that to one spelling; it is the same
chart-on-whichever-exists idiom as the network-counter regex above.

On an **already-running** Postgres volume (init scripts won't re-run):

```bash
# After adding grafana to APP_DATABASES + GRAFANA_DB_PASSWORD in .env:
make provision-app app=grafana
make provision-monitoring-role   # postgres-exporter role (idempotent)
make provision-grafana-litellm   # Grafana's read-only role on LiteLLM's spend log (idempotent)
```

**macOS / Docker Desktop:** node-exporter and cAdvisor see Docker Desktop's
Linux VM, not the Mac host hardware — CPU/RAM/disk panels on **Infra
overview** are best-effort and describe the VM's 6 vCPU / 12 GB / 100 GB, not
the Mac's. That is what the **macOS machines** dashboard above is for: it
reads a node_exporter running on the Mac itself. Container metrics and logs
still work. cAdvisor is the service most likely to need attention after the
move off Colima; see the note on its mounts in `docker-compose.yml`.

## CI: nightly PR validation

The Prefect flow `pr-validation` (`prefect/flows/pr_validation.py`) runs at
03:00, walks the open non-draft PRs on GitHub, and for each one clones the
head into `/tmp/infra-ci`, renders a throwaway `.env` into it
(`scripts/ci-fake-env.sh`), and runs these checks:

| check | what it catches |
|---|---|
| `prepare workspace` | a PR that breaks `ci-fake-env.sh` itself |
| `check-env` | a new `.env.example` key that nothing else would notice until a container died on its own config |
| `json/yaml` | a broken Grafana dashboard or Keycloak realm — Grafana boots fine and is just missing it |
| `shellcheck` | `scripts/*.sh`, `postgres/initdb/*.sh` |
| `compose config` | an unsatisfied `${VAR:?}`, a malformed service — both kill a deploy before any container starts |
| `nginx -t` | a typo in a new vhost. Every `make up` force-recreates nginx, so this one takes down *all* ingress at deploy time |
| `promtool` | `prometheus.yml` plus its `file_sd` target files |

It posts one comment per PR and updates it on the next run rather than
stacking a new one. A failing check fails that PR's mapped task, so the
Prefect UI shows which PR is red without opening GitHub.

Setup is one Secret block: in `https://prefect.infra.famillelallier.net`,
**Blocks → Secret**, name `infra-ci-github-token`, value a PAT with
`pull_requests:write`. It is a Secret block rather than a `.env` key for the
same reason `PORTAINER_API_KEY` lives in `.portainer.env`: `.env` goes to
containers wholesale and to Portainer as the stack env, and this token can
write to GitHub.

Two caveats worth knowing before relying on it. The checks run as *sibling*
containers through the Docker socket, which is mounted on `prefect-flows`
only — that socket is root on the daemon, which is why the Prefect API
requires `PREFECT_AUTH_STRING`. And a 03:00 schedule does not fire on a
sleeping Mac: either `sudo pmset repeat wakeorpoweron MTWRFSU 02:55:00`, or
move the schedule. `CLAUDE.md` ("Prefect: pipelines") has the rest, including
the `organize-inbox` flow.

## CD: deploying on a push to main

A push to `main` that touches anything a container reads redeploys the stack
through Portainer, via `.github/workflows/deploy.yml`. `workflow_dispatch`
runs it by hand, with a `pull_images` toggle that switches `make up` for
`make pull`. Docs-only pushes are skipped — a deploy force-recreates every
container, `dns` included, so it costs a brief LAN DNS outage.

It runs on a **self-hosted runner**, and has to: Portainer's API is on
`${LAN_IP}:9443` and otherwise only on `infra-net`, with no public ingress,
so a GitHub-hosted runner cannot reach it. There are seven runners
(`ai`, `darkangel`, `ea`, `heaven`, `infra`, `moria`, `rag`, one per repo), together a
Portainer stack `runners` of their own — outside `infra`, so a `make up` never
recreates a runner mid-job. Portainer reads `docker-compose.runners.yml` from
GitHub main: merge before `make runners-up`.

Setup is seven tokens, a `make`, and one settings change:

```bash
# 1. one fine-grained PAT per repo, Administration: read and write on that
#    repo only (GitHub -> Settings -> Developer settings; minted in the web UI).
#    Caveat: a compromised job on darkangel, heaven or infra (they hold the
#    Docker socket) can read all seven tokens off the other runners.
make runners-env        # paste the seven; writes .runner.env, mode 600

# 2. .portainer.env needs PORTAINER_API_KEY and PORTAINER_PINNEDPUBKEY
#    (INFRA_HOST comes from the Makefile; PORTAINER_URL optionally overrides);
#    then deploy the stack
make runners-up
make runners-status     # per repo: the container here, and what GitHub has
make runners-logs       # until "Listening for Jobs"
```

`make runners-status` answers the question that bites: the runners are
`EPHEMERAL`, so each de-registers after a job, and a container that is up says
nothing about whether GitHub still has a runner for the next one. A job whose
labels match nothing queues silently rather than failing.

`runners-up`, `-down`, `-pull` and `-restart` are stack redeploys that recreate
all seven runners, so they refuse while any job is running;
`FORCE=1 make runners-down` overrides. If GitHub cannot be reached to ask they
warn and continue. `make runners-pull` is the fix for a runner GitHub has
stopped accepting (the image tag moves on purpose).

Branch protection and Actions settings for the five repos come from
`scripts/github-harden.sh <darkangel|ea|heaven|infra|moria>`: a dry run by
default (prints the `main-protection` ruleset and the diff against GitHub,
writes nothing). `--apply` is manual and per repo, with your own `gh` login,
and **Infra last, only after `test` has run green on a real PR** (the Infra
ruleset requires it and has no bypass). It refuses if a required check is not
a job of an unfiltered `pull_request` workflow, or has no successful run on the
latest commit of the default branch, since either would block every merge. If
Infra PRs are ever stuck on a red `test`, disable the ruleset at repo
Settings → Rules → Rulesets → `main-protection`. Old
rulesets (`Main`, `Protect Main`) are listed and left alone.

Then check it is listed at **Settings → Actions → Runners**, and set
**Settings → Actions → General → "Fork pull request workflows from outside
collaborators"** to *Require approval for all outside collaborators*.

If the host checkout is not at `/run/desktop/mnt/host/c/Users/nicol/OpenCode/Infra`
or the Docker host is not `192.168.1.252`, override them as repository
variables `INFRA_CHECKOUT` / `INFRA_HOST` (Settings → Secrets and variables →
Actions → Variables) rather than editing the workflow.

What the job actually does, in one throwaway container with the host checkout
mounted: bring that checkout to `origin/main`, then `make up` — so the vault
renders `.env`, `check-env` validates it, and `portainer-stack.sh` redeploys.
The runner's own `actions/checkout` tree only supplies the script; the
deployed bind mounts come from the host checkout, and confusing the two is
the failure mode the drift guard catches.

Two things worth knowing before relying on it. The `infra` runner
(like `darkangel` and `heaven`; `ea` and `moria` get none) holds
`/var/run/docker.sock` — root on this daemon, the same power Portainer's UI
has — so **merging to main is now enough to run code on the host**; a
PR-required `main` ruleset is what keeps that set small. And **no workflow on
a self-hosted label may ever trigger on `pull_request`**: this repo is public, and a fork's
PR brings its own workflow file. `CLAUDE.md` ("CI: deploying on a push to
main") has the rest, including why the checkout is mounted at the same path
on both sides and why `DOCKER_HOST` is set to the socket.

## Portainer

Web UI for this host's Docker daemon — containers, images, volumes,
networks, logs, and an exec console — at
`https://portainer.infra.famillelallier.net`.

```bash
make portainer-up        # start it on its own (nginx must be running too)
make portainer-logs
make portainer-down      # stop + remove the container, keep portainer-data
```

Portainer is not part of `docker-compose.yml`: it *deploys* that stack.
Start it first, create the admin account, then create an access token
(My account → Access tokens) and put it in `.portainer.env` (gitignored,
`PORTAINER_API_KEY=...`, next to `.env` but never sent to a container) —
`make up` needs it. See CLAUDE.md "Portainer-managed stack" for why bind
mounts use `${INFRA_DIR}`, why `make up` insists on `origin/main`, and why
it also insists on the main checkout rather than a worktree.

It is the one exception to the single-ingress rule: it publishes 9443 (UI,
TLS), 9000 (UI, HTTP) and 8000 (Edge agent) on `LAN_IP` itself, so
`https://<LAN_IP>:9443` works even while the infra stack — nginx included —
is down. It is also reachable through NGINX at
`portainer.infra.famillelallier.net` (`nginx/conf.d/portainer.conf`). That
hostname is covered by the existing
`*.infra.famillelallier.net` cert and DNS wildcard, so no `gen-certs.sh` SAN
or `dns-provision.sh` zone is needed.

Two things worth knowing:

- **First visit creates the admin account, and the window is short.** If you
  don't set the password within a few minutes of the container's first
  start, Portainer disables that form as a security measure and the UI says
  so; `make portainer-restart` reopens it.
- **The UI is root on the Docker daemon.** Portainer mounts
  `/var/run/docker.sock` read-write because managing containers is the whole
  point of it, so anyone who reaches the page and gets past its login can
  start a privileged container. Its own admin account is the only gate —
   unlike `jarvis.famillelallier.net`, this vhost is not behind
   oauth2-proxy/Keycloak.

### Watching Portainer itself

Portainer CE exposes no `/metrics` endpoint, so to scrape Portainer from the
LGTM stack you run `scripts/portainer-metrics.py` — a host-side exporter that
polls the Portainer REST API and re-exports it in Prometheus text format. It
lives on the **host, not in a container**: its only credential is a
full-admin `PORTAINER_API_KEY`, which is a Docker-daemon-root secret that
CLAUDE.md "Portainer-managed stack" forbids reaching any container (`.env` is
handed to containers via postgres's `env_file`). It reads that same token out
of `.portainer.env` (the file `scripts/portainer-stack.sh` already uses), so
the token never lands in a container's filesystem, env, or process list.

```bash
python3 scripts/portainer-metrics.py --config .portainer.env   # serve on :9999
python3 scripts/portainer-metrics.py --once --selftest         # parse/render checks, no network
```

It is stdlib-only, so it runs under the Mac's system `python3` with no install
step. Defaults: bind `0.0.0.0:9999`, poll the API every 30s. The base URL falls
back through `--base-url` → `PORTAINER_BASE_URL` (in `.portainer.env`) →
`https://127.0.0.1:9443`; TLS verification is off, exactly like the `-k`
`api()` helper in `portainer-stack.sh` (the API sits behind Portainer's 9443
self-signed cert). A failed poll keeps the last good reading and bumps
`portainer_exporter_scrape_errors_total` instead of dropping the target.
The `127.0.0.1` fallback only works on the machine that hosts Portainer: on a
Mac, set `PORTAINER_BASE_URL=https://192.168.1.252:9443` (the laptop's
`LAN_IP`) in `.portainer.env`, or pass `--base-url`, or
`portainer_controlplane_up` stays at 0.

To feed it to Prometheus, point a job at the Mac's LAN address (give it a
DHCP reservation, as for the `macos` targets — `host.docker.internal` is the
Windows Docker host, not the Mac). Add a job to
`monitoring/prometheus/prometheus.yml`:

```yaml
   - job_name: portainer
     static_configs:
       - targets: ["192.168.1.142:9999"]   # the Mac's LAN address
```

What it exports: `portainer_controlplane_up` (1 when the API answered the last
poll), `portainer_exporter_scrape_total` / `_scrape_errors_total`,
`portainer_api_last_success_timestamp_seconds`, `portainer_version`,
`portainer_ram_total_bytes`, `portainer_endpoint_count{type=}`,
`portainer_stack_count{status=}` (`stopped`/`running`/`unknown`), and per-stack
`portainer_stack_running` / `portainer_stack_status` / `portainer_stack_repository`
/ `portainer_stack_last_deploy_timestamp_seconds` (a git stack's last
successful snapshot update).

## Notifications

`ntfy` lets applications on `infra-net` notify people. It publishes no host port:

| Channel | Service | Address on `infra-net` | From a browser / phone |
|---|---|---|---|
| Push | `ntfy` | `http://ntfy` | `https://ntfy.infra.famillelallier.net` |

`ntfy` is deny-all (the `ntfy-server` config in `docker-compose.data.yml`): no topic is readable or writable
without a user or token. Its users, ACLs and tokens live in the `ntfy-data`
volume. The NGINX vhost is deliberately not behind oauth2-proxy, since phones
and apps authenticate with a token or Basic auth.

**Variables for applications.** These are conventions for the application's
own `.env` / compose file, not variables Infra reads. There are no `NTFY_*`
variables in Infra's `.env`.

| Variable | Value |
|---|---|
| `NTFY_URL` | `http://ntfy` |
| `NTFY_TOKEN` | the token printed by `make ntfy-provision` |
| `NTFY_TOPIC` | `<app>-<category>`, e.g. `jarvis-alerts` |

Publishing a push:

```bash
curl -H "Authorization: Bearer $NTFY_TOKEN" \
     -H "Title: Backup finished" -H "Priority: default" \
     -d "Nightly backup OK" "$NTFY_URL/$NTFY_TOPIC"
```

**Giving an application access.**

```bash
make ntfy-provision app=<name> [topic=<prefix>]
```

This creates the user `<name>` if missing, lets it **write only** to
`<prefix>-*` (`prefix` defaults to the app name), and prints one new token on
stdout (progress goes to stderr). Every run mints a **new** token and older
ones stay valid: revoke them with `docker compose exec ntfy ntfy token list`
and `ntfy token remove <token>`. The account's password is random and never
shown; the app uses the token.

**Receiving on a phone.** Create a human user who can read everything:

```bash
docker compose exec ntfy ntfy user add <name>      # prompts for a password
docker compose exec ntfy ntfy access <name> '*' read-only
```

Install the ntfy app, set the default server to
`https://ntfy.infra.famillelallier.net` (the phone must trust the local CA,
see "Certificates"), log in, and subscribe to the topics.

**Mail deliverability.** Set up SPF, DKIM and DMARC for `famillelallier.net`
at the *public* DNS provider and the smarthost (Workspace: Admin console →
Gmail → Authenticate email). Technitium only serves the LAN and has nothing
to do with it.

**Limits.**

- Nothing is reachable outside the LAN without a VPN, phones included.
- Outgoing mail is capped by the smarthost's quota (Gmail/Workspace limits).
- `upstream-base-url` is `https://ntfy.sh`: iOS and Play-Store Android get
  instant delivery, since APNs/FCM need ntfy.sh as a relay. ntfy.sh receives
  only a poll request (topic hash, never content). Removing the line gives
  Android (F-Droid build) its own connection, but iOS then gets delayed
  delivery.

## Dev sessions

Claude Code in a container per GitHub repo, over SSH, with egress limited to
Anthropic, GitHub and the package registries. Design and caveats: CLAUDE.md
"Dev sessions".

Once, on the stack (after this is merged):

```bash
# your public key(s) into dev/gateway/authorized_keys, commit, then:
make dev-image                      # builds the dev images on the Mac Studio from main (FORCE=1 rebuilds)
make dev-up                         # stack `dev` (egress proxy + SSH gateway) on the Mac Studio
```

Nothing else: `devbox create` makes the `devbox` bucket and each session's
S3 identity itself.

LiteLLM from a session goes through its own nginx listener, `:4443`, not the
shared `:443` (owner steps after merging this change): set `llm.base_url` to
`https://litellm.infra.famillelallier.net:4443` in each devbox `config.toml`;
let inbound TCP 4443 through the deploy host's firewall (the Windows laptop
running Docker Desktop) for the LAN; `make dev-up` for the new squid rules; then
rerun `scripts/dev-isolation-check.sh <name>`.

Existing sessions keep the old `ANTHROPIC_BASE_URL` in their Portainer stack env
(written at `devbox create`; `devbox token` and `resume` do not rewrite it). In the
same sitting as `make dev-up`, for each session set
`ANTHROPIC_BASE_URL=https://litellm.infra.famillelallier.net:4443` in its stack env
and Update the stack (or `devbox delete` then `create`: work and login come back
from S3). The old squid refuses :4443 and the new one refuses :443, so do both together.

Once, on each Mac/PC: `cargo install --path dev/cli`, then write
`config.toml` in the OS config dir (`devbox` names the path in its error
when it is missing; macOS: `~/Library/Application Support/net.famillelallier.devbox/`,
Windows: `%APPDATA%\famillelallier\devbox\config\`), mode 600:

```toml
portainer_url = "https://portainer.infra.famillelallier.net"
ca_cert = "/Users/me/OpenCode/Infra/certs/infra-ca.crt"   # a copy of the stack's CA
api_key = "ptr_..."            # Portainer -> My account -> Access tokens
endpoint_id = 6                # the Mac Studio, where sessions run
ssh_host = "192.168.1.252"      # LAN_IP (nginx passes :2222 to the Mac Studio)
pubkey_path = "/Users/me/.ssh/id_ed25519.pub"
# extra_pubkeys = ["ssh-ed25519 AAAA... me@windows-pc"]   # your other machines
# catalogs = ["anthropics/claude-plugins-official", "me/my-plugins"]
max_active = 2                 # the Mac Studio VM has 8 GiB
# mem_limit = "1536m"
# cpus = "2"
# [llm]                        # Claude Code in new sessions uses the LLM gateway
# base_url = "https://litellm.infra.famillelallier.net:4443"
# api_key = "sk-..."           # a LiteLLM virtual key, never the master key
# model = "qwen3.8:27b-mlx"    # balanced between the MacBook's and the Mac Studio's Ollama
# ca_cert = "/Users/me/OpenCode/Infra/certs/infra-ca.crt"
```

Then:

```bash
devbox create jarvis --repo nicolaslallier/Jarvis   # asks for the token, then plugins
ssh dev-jarvis                                     # lands in tmux; first time: run `claude` and log in
devbox list
devbox stop jarvis      # pushes /work and Claude's state to the bucket first
devbox resume jarvis
devbox token jarvis     # a new token when the old one expires
devbox delete jarvis    # keeps the bucket copy; create (same repo) restores from it
```

The token is a fine-grained PAT on that one repository with Contents and
Pull requests read/write, and **not** Administration; `create` refuses a
repo whose default branch is not protected. `scripts/dev-isolation-check.sh
<name>` checks a session's network box; `make dev-test` runs the CLI tests
and the image/state checks on this machine's Docker.

## Connecting an application repo

1. Add a database + role for the app: put its name in `APP_DATABASES` in
   `.env` (comma-separated) and set `<APPNAME>_DB_PASSWORD` before the
   *first* `make up` — `docker-entrypoint-initdb.d` scripts only run once,
   against an empty volume. If the stack is already running, use
   `make provision-app app=<name>` instead (and still add it to `.env` so a
   future full recreate stays in sync).
2. In the app's own `docker-compose.yml`, join the external network and
   connect to Postgres by service name:

   ```yaml
   services:
     myapp:
       # ...
       networks:
         - infra-net
       environment:
         DATABASE_URL: postgres://myapp:${MYAPP_DB_PASSWORD}@postgres:5432/myapp

   networks:
     infra-net:
       external: true
   ```

3. To route HTTP traffic through NGINX, copy
   [`nginx/conf.d/app.conf.example`](nginx/conf.d/app.conf.example) to
   `nginx/conf.d/<name>.conf` and point it at the app's service name. If
   you've set up the `dns` service (see "DNS" above), the hostname resolves
   automatically — the wildcard covers every `*.infra.famillelallier.net`
   name. Otherwise, add it manually (see `make hosts`).
4. Optional: send OpenTelemetry traces to Alloy on `infra-net`
   (`OTEL_EXPORTER_OTLP_ENDPOINT=http://alloy:4318`). Container logs are
   collected automatically via the Docker socket — no app changes needed
   for Loki.

## Layout

```
docker-compose.yml       postgres, pgadmin, keycloak, s3, s3-admin, rabbitmq, openbao, nginx, dns, LGTM + exporters
docker-compose.portainer.yml  portainer (deploys the stack above)
nginx/nginx.conf         http{} (web) + stream{} (Postgres + AMQP TCP passthrough)
nginx/conf.d/            per-hostname HTTPS server blocks
nginx/stream.d/          Postgres + RabbitMQ TCP proxy blocks
openbao/config.hcl       OpenBao server config (raft storage, static seal, declarative audit)
postgres/initdb/         first-run schema/extension/provisioning scripts
rabbitmq/                enabled_plugins (management + prometheus)
monitoring/              prometheus, loki, tempo, alloy, grafana provisioning
monitoring/prometheus/targets/  file_sd target lists (Windows machines, Macs)
scripts/                 check-docker.sh, migrate-volumes.sh, gen-certs.sh, provision-app.sh, print-hosts-entries.sh, dns-provision.sh, dns-check.sh
scripts/gen-seal-key.sh       OpenBao's auto-unseal key (openbao/seal.key)
scripts/vault-init.sh         initialise the vault; vault-seed/-env/-cli.sh drive it afterwards
scripts/portainer-stack.sh    make up/down/pull/clean via Portainer's API
scripts/portainer-metrics.py  host-side exporter: Portainer API -> Prometheus (:9999)
```

See [CLAUDE.md](CLAUDE.md) for the architecture notes and gotchas that
matter when changing this stack.
