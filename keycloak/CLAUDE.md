# Keycloak realms and oauth2-proxy gates

Moved out of the root CLAUDE.md so it loads only when working here.

## Jarvis: Keycloak login gate (oauth2-proxy)

`jarvis.famillelallier.net` (and its `.infra.` alias) is one of the two
application vhosts in this repo that require a login. Every
other backend app listed in "Single-ingress rule" above is reachable by
anyone who can resolve its hostname. The gate is the standard
`oauth2-proxy` + NGINX `auth_request` recipe:

- **`keycloak/realm-import/jarvis-realm.json`** — a dedicated realm
  (`jarvis`), separate from `nurse-realm.json`, holding one confidential
  client (`clientId: jarvis`) with a single redirect URI
  (`https://jarvis.famillelallier.net/oauth2/callback`, owned by
  oauth2-proxy, not the Jarvis app itself). It deliberately omits both a
  client `secret` (Keycloak auto-generates one for a confidential client
  on import, so no secret value — even a placeholder — ever lands in git)
  and a `users` array (a real login password shouldn't live in a
  committed JSON file either). Both are manual admin-console steps after
  the first `make up` — see the `JARVIS_OAUTH_CLIENT_SECRET` comment in
  `.env.example`. This mirrors `nurse-realm.json`'s own seed-user
  precedent: `NURSE_SEED_PASSWORD`/`EXAMINER_SEED_PASSWORD` are likewise
  applied after boot via `make keycloak-seed-users`, not baked into the
  realm JSON.
- **`oauth2-proxy` service** (`docker-compose.yml`) — publishes no host
  port; reached only by `nginx` over `infra-net` at
  `oauth2-proxy:4180`. Its own `OAUTH2_PROXY_UPSTREAMS` is a dummy
  (`static://202`) because it's never used as an actual reverse proxy
  here, only as the `auth_request` subrequest target and the handler for
  `/oauth2/*` (sign-in, callback, logout). Points at Keycloak via the
  internal `http://keycloak:8080/realms/jarvis` issuer URL, not the
  external `https://keycloak.famillelallier.net` one, for the same
  same-network reason every infra-net client uses service names
  (hairpinning back out through NGINX from inside `infra-net`). This
  internal-URL/external-issuer split hits a real Keycloak hostname-v2
  quirk — `KC_HOSTNAME` is set to the full external URL
  (`https://keycloak.famillelallier.net`, not a bare hostname) so the
  discovery document's `issuer` is stable regardless of which request
  triggers it, but that issuer then never matches the internal
  `OIDC_ISSUER_URL` used to fetch it, so strict verification always
  fails. `OAUTH2_PROXY_INSECURE_OIDC_SKIP_ISSUER_VERIFICATION=true` is
  therefore enabled — this is the documented escape hatch, deliberately
  on here rather than the exceptional case. oauth2-proxy's own
  server-to-server calls (token exchange, jwks) hit the endpoints named
  in that discovery doc, i.e. the external `https://keycloak.famillelallier.net`
  hostname — which otherwise has no route from inside `infra-net` — so
  the `nginx` service carries a `keycloak.famillelallier.net` network
  alias pointing that hostname back at itself (it already TLS-terminates
  and proxies it via `nginx/conf.d/keycloak.conf`). Those calls then hit
  the local dev CA (`certs/infra-ca.crt`), which isn't in oauth2-proxy's
  default trust store and whose distroless image has no shell for a
  `--provider-ca-file`-at-build-time trick; instead
  `scripts/gen-certs.sh`'s `gen_oauth2proxy_bundle` bakes a
  `certs/oauth2proxy-ca-bundle.crt` (the image's own CA bundle plus our
  CA) that's bind-mounted over `/etc/ssl/certs/ca-certificates.crt`, so
  every Go `http.Client` in the process picks it up via the system pool.
  The `keycloak` service also carries a `healthcheck` (`/health/ready` on
  its management port, probed with a `/dev/tcp` one-liner since the image
  ships no curl/wget) so `oauth2-proxy` can `depends_on: condition:
  service_healthy` instead of `service_started` — without it, oauth2-proxy
  starts as soon as Keycloak's container process launches, long before its
  HTTP listener is actually up, and its one-shot OIDC discovery call fails
  with a DNS/connection error that only clears on a lucky restart.
- **`nginx/conf.d/jarvis.conf`** — adds `location = /oauth2/auth`
  (internal-only `auth_request` target), `location /oauth2/` (proxies
  sign-in/callback/logout to oauth2-proxy), and gates the existing
  `location /` with `auth_request` + `error_page 401 = /oauth2/sign_in`.
  `location /api/` (the backend API and its `/ws/ingest-status` WebSocket) is
  gated by the same `auth_request`, but answers a bare 401 (no `error_page`
  redirect: API and WebSocket clients cannot follow an HTML sign-in page), and
  sets `X-User`/`X-Email` after the proxy snippet so a client cannot forge
  them. The session cookie is same-origin, so the browser sends it on API
  calls and the WebSocket upgrade. `OAUTH2_PROXY_WHITELIST_DOMAINS` is limited
  to the two Jarvis hostnames; a relative `rd` (as the Portail sends) is
  always allowed.

## Portail: reuses the Jarvis gate

`nginx/conf.d/portail.conf` (the AI repo's portal) auth_requests the same
`oauth2-proxy` as Jarvis (`192.168.2.68:4180`, realm `jarvis`, client
`jarvis`). No new client and no redirect URI: oauth2-proxy always sends the
browser to its one `REDIRECT_URL` (Jarvis's callback), sets the session
cookie on `.famillelallier.net`, and the Portail's `rd` is a relative path, so it
needs no `WHITELIST_DOMAINS` entry (the whitelist is the two Jarvis hostnames). The portal reads
`X-Auth-Request-Email` (`SET_XAUTHREQUEST`), so the user needs a verified
email. The ceiling: anyone in realm `jarvis` gets the portal too. When that
stops being true, give it its own client and group in realm `infra` and an
`oauth2-proxy-portail` on :4183, the `oauth2-proxy-prefect` recipe.

## EA: token verification, no gateway

`keycloak/realm-import/ea-realm.json` seeds a dedicated realm (`ea`),
separate from `jarvis`/`nurse`, for the EA application in the `EA` repo.
It holds three clients — `ea-spa` (public, PKCE, the SPA's browser
sessions), `ea-mcp` (public, PKCE, an agent talking to `/mcp` via the same
authorization-code flow but with a loopback redirect since there is no
browser origin to restrict it to) and `ea-pipelines` (confidential, service
account only — no human ever logs in as it) — plus two realm roles:
`ea-editor`, that gates writes (reading the catalogue needs no role), and
`ea-approver`, that approves, rejects and locks elements and publishes
packages (EA `docs/adr/0048`). Neither is composite: `ea-approver` does
**not** imply `ea-editor`, so a person who approves and edits holds both. All
three clients carry an `oidc-audience-mapper` stamping `ea-api` into the
access token, because the EA API validates that audience rather than
trusting whichever client requested the token.

Every `redirectUris` entry is an **exact** callback, never a trailing
`*`: Keycloak's match for a trailing `*` is a plain string prefix, so
`http://localhost:*` also matches
`http://localhost:1234@evil.example/callback` (a browser reads `1234` as
userinfo and goes to `evil.example`) — a wildcard redirect is an open
redirect. `ea-spa` lists `https://ea.infra.famillelallier.net/auth/callback`
plus the two Vite-dev loopback forms, all at the SPA's one callback path;
its `post.logout.redirect.uris` attribute holds the matching bare origins,
`##`-joined (Keycloak's multi-value separator for that attribute, not a
JSON array); `webOrigins` stays `["+"]`, which derives allowed CORS origins
from those exact redirect URIs rather than naming its own wildcard. A LAN
origin for the Vite dev server is **not** a missing redirect URI: on plain
http (`http://192.168.x.y:5173`) the SPA cannot even start the login,
because PKCE needs `crypto.subtle` and browsers only expose it in a secure
context — so reach Vite as `http://localhost:5173` (from another machine,
`ssh -L 5173:127.0.0.1:5173 -L 8000:127.0.0.1:8000 <host>`) or through the
https vhost, never by adding the LAN origin in the console (EA
`docs/adr/0032`). `ea-mcp` lists exactly one redirect URI,
`http://localhost:33418/callback` — Claude Code (2.1.270) opens a loopback
callback on the port its own `.mcp.json` pins as `callbackPort` for
`clientId: ea-mcp`; the two numbers must always agree, so changing EA's
`.mcp.json` means changing this realm file (and the live realm) to match,
never the other way only.

Unlike Jarvis, there is **no oauth2-proxy and no `auth_request`** on the
EA vhost itself: the EA API and its `/mcp` transport verify the JWT
themselves (EA `docs/adr/0032`), so `nginx/conf.d/ea.conf` needs no change
and this realm adds no NGINX location *there*. Keycloak is still reached
the normal way, at `https://keycloak.famillelallier.net`.

The realm also serves a second application, DarkAngel (the `DarkAngel`
repo, vhost `nginx/conf.d/darkangel.conf`), through `darkangel-spa`: a
public PKCE client built exactly like `ea-spa` — the same three exact
`/auth/callback` redirect URIs on its own host, `webOrigins ["+"]` — whose
mapper stamps `darkangel-api` instead of `ea-api`, so a token minted for one
app is rejected by the other's API. Its `post.logout.redirect.uris` keep a
trailing `/` (the SPA sends `origin + BASE_URL`, matched exactly). Like EA,
the DarkAngel API verifies the JWT itself; its vhost has no `auth_request`.
The live realm predates this client, so DarkAngel's
`make keycloak-client` (`scripts/provision-keycloak-client.sh` there)
creates or updates it through the admin API.

`ea-realm.json` carries a **`users` array**, deliberately, where
`jarvis-realm.json` deliberately has none: `ea-pipelines`'s service
account is not a human who logs in with a password, it is how the worker
itself authenticates, so the only way to hand it the `ea-editor` role at
import time is a `users` entry named `service-account-<clientId>` with
`serviceAccountClientId` set and no `credentials` — Keycloak creates that
user automatically for any client with `serviceAccountsEnabled: true`, and
the import is just attaching a role to the user it will create anyway.
Nothing sensitive lands in the file: no password, and the confidential
client's secret is still Keycloak-generated on import, copied out of the
console afterwards exactly like `jarvis`'s.

`--import-realm` only seeds a realm that does not exist yet — editing this
file after the first `make up` does not touch the live `ea` realm; repeat
the change in the admin console too. `ea-approver` arrived after the live
realm, so `make keycloak-ea-approver user=<username>`
(`scripts/keycloak-ea-approver.sh`, kcadm in the Keycloak container, run
where `make keycloak-seed-users` runs) creates it there if missing, refuses a
composite one, and grants it to that user; idempotent. Without `user=` it
lists the humans holding `ea-editor`. The import has no human user, so the
grant itself never comes from this file.

Every realm import file carries brute-force protection (10 failures within
12 h, temporary lockout from 60 s up to 15 min, never permanent). The import
does not update live realms: owner step, run `make keycloak-harden` once
(`scripts/keycloak-harden.sh`, all of `master infra jarvis ea nurse`; `master` has no import file, so only the script hardens it;
idempotent; a realm absent from the server is skipped with a warning, a failed
update is named and the exit status is non-zero).

## Infra: SeaweedFS admin gate, STS and Prefect (realm `infra`)

`keycloak/realm-import/infra-realm.json` — the home for infra tooling SSO.
No client secrets and no `users` array in git; create humans in the console
with a **verified email** (oauth2-proxy rejects an unverified one with a
bare 500 on `/oauth2/callback`) and add them to a group.

- Groups `s3-admin`, `s3-readwrite`, `s3-readonly`, `prefect`, emitted as the `groups`
  claim by a group-membership mapper with **Full group path off** — both
  oauth2-proxy (`OAUTH2_PROXY_ALLOWED_GROUPS`) and SeaweedFS's STS
  `roleMapping` match the bare name, and `/s3-admin` would match neither.
- `s3-admin`: confidential, PKCE S256, one exact redirect URI
  `https://s3-admin.infra.famillelallier.net/oauth2/callback`. Its secret
  goes into `S3_ADMIN_OAUTH_CLIENT_SECRET` after the first deploy
  (`check-env` warns until then; `oauth2-proxy-infra` crash-loops).
- `s3-sts`: public, device authorization grant only. Its tokens are
  exchanged at `https://s3.infra.famillelallier.net` for temporary keys
  (`AssumeRoleWithWebIdentity`; roles in `seaweedfs/iam.json.tmpl`). The
  STS side trusts only `iss == https://keycloak.famillelallier.net/realms/infra`
  and fetches JWKS from the internal `http://keycloak:8080/...` URL, so `s3`
  needs no CA trust. `roleMapping` only picks which role a request names by
  default — it does not gate which role may be assumed; that gate is each
  role's trust policy in `seaweedfs/iam.json.tmpl`, which requires both that
  issuer and a matching `groups` claim (`s3-admin` for `S3AdminRole`,
  `s3-readwrite` or above for `S3WriteRole`, `s3-readonly` or above for
  `S3ReadOnlyRole`). A user in no group gets no credentials for any role.
- `prefect`: confidential, PKCE S256, one exact redirect URI
  `https://prefect.infra.famillelallier.net/oauth2/callback`, for
  `oauth2-proxy-prefect` (`OAUTH2_PROXY_ALLOWED_GROUPS: prefect`). Its secret
  goes into `PREFECT_OAUTH_CLIENT_SECRET`. The realm already exists on the
  live cluster, so this client and the `prefect` group were created there
  with `kcadm`, not by import.

`--import-realm` only seeds a realm that does not exist yet — edit the live
realm in the console too after changing this file.
