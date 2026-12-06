# Correctifs de la revue de sécurité (2026-12-06) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fermer les constats de la revue de sécurité du 2026-12-06 (sandbox `pr-validation`, policy `ea-deploy`, ports publiés, `/api/` de Jarvis, sortie LiteLLM des sessions dev, Keycloak, liste de refus LiteLLM, passerelle PII, épinglage des actions, divers) et empêcher leur retour par un test dans `make test`.

**Architecture:** Chaque constat devient (1) un test qui échoue sur le code actuel, (2) le correctif minimal, (3) la mise à jour du passage de `CLAUDE.md`/README qui le décrit. Les gardes statiques (compose, vhosts, squid, policies, workflows) vont dans un nouveau `scripts/test_security_guards.py` (stdlib + pyyaml), appelé par `scripts/test.sh` comme les autres `scripts/test_*.py`. Les gardes de code vont dans les fichiers de test existants du module concerné.

**Tech Stack:** Docker Compose, NGINX, squid, OpenBao HCL, Keycloak realm JSON + kcadm, Python 3.12 (Prefect flow, gate LiteLLM), bash.

**Spec:** la revue de sécurité de la conversation du 2026-12-06 ; les constats sont recopiés ci-dessous, tâche par tâche, avec le fichier et la ligne.

## Global Constraints

- Travailler dans un worktree sur la branche `fix/security-review-2026-12-06` ; jamais de push sur `main`, jamais de merge, jamais de `make up` : un merge sur `main` redéploie la prod.
- Une tâche = un commit (ou plus), message `fix(<zone>): …`, terminé par `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Tout test passe par `make test` (`scripts/test.sh`) ; un nouveau script de test y est ajouté sur le modèle du bloc `test_portail_vhost.py` (lignes 94-99) : `pass`/`fail`.
- Ne jamais ajouter de `ports:` à un backend (règle d'entrée unique de `CLAUDE.md`) ; NGINX résout toujours ses upstreams avec `set $upstream` + `resolver 127.0.0.11`.
- Les `add_header` au niveau `server` ou `location` font perdre l'`X-Trace-Id` hérité : n'en ajouter aucun dans `snippets/ssl.conf`.
- Les changements qui exigent une action sur la prod (vault, Keycloak live, rotation de token) ne sont **pas** exécutés : ils deviennent des « étapes propriétaire » dans le README et dans la description de la PR.
- Docs en anglais dans `CLAUDE.md`/README (c'est leur langue), même ton que l'existant.

## Review Focus

1. Un lien symbolique *dans un sous-dossier* du clone (pas seulement à la racine, p. ex. `nginx/conf.d/x.conf -> /etc/passwd`) doit faire échouer `pr-validation` avant toute exécution de conteneur : test dans la tâche 1.
2. Une PR de fork dont la branche s'appelle `main` doit être clonée depuis `refs/pull/<n>/head` et le SHA vérifié : test dans la tâche 1.
3. Une session dev qui fait `CONNECT litellm.infra.famillelallier.net:443` (l'ancien port) doit être refusée, pas seulement le nouveau port autorisé : assertion dans la tâche 6.
4. Une requête `/api/ws/ingest-status` (WebSocket) de Jarvis sans cookie doit recevoir 401, pas une redirection HTML : assertion dans la tâche 4.
5. Un alias de `local_models` dont **une seule** des deployments du routeur est cloud doit être traité comme cloud (masqué), pas local : test dans la tâche 9.

---

### Task 1: `pr-validation` — refuser les liens symboliques, durcir les conteneurs de check, cloner la bonne tête de PR

Constats : élevée n°1 (bind de sous-chemins qui suivent un lien sur l'hôte), faibles n°2 (glob qui suit les liens dans `prefect-flows`) et n°3 (clone du dépôt de base avec la branche du fork).

**Files:**
- Modify: `prefect/flows/pr_validation.py` (`_docker_run` l.107-155, `_run_all` l.374-425, `run_checks` l.452-493, nouvelle fonction)
- Test: `prefect/flows/test_pr_validation.py`
- Docs: `CLAUDE.md` § « `pr-validation` » (4e puce : la sandbox couvre maintenant aussi `nginx -t`/`promtool`)

**Interfaces:**
- Produces: `_refuse_symlinks(workspace: str) -> str | None` — renvoie le premier chemin relatif qui est un lien (en parcourant tout l'arbre avec `os.walk(followlinks=False)`, dossiers et fichiers), `None` s'il n'y en a pas.
- Produces: `_check_kwargs() -> dict[str, Any]` — durcissement commun aux conteneurs de `_checks()` : `network_mode="none"`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges"]`, `read_only=True`, `tmpfs={"/tmp": "size=16m", "/var/cache/nginx": "size=16m", "/var/run": "size=1m"}`, `user="65534:65534"`, `mem_limit="512m"`, `pids_limit=256`.

- [ ] **Step 1: Écrire les tests qui échouent**

```python
def test_symlink_anywhere_refuses_the_run():
    with tempfile.TemporaryDirectory() as ws:
        os.makedirs(os.path.join(ws, "nginx", "conf.d"))
        os.symlink("/etc/passwd", os.path.join(ws, "nginx", "conf.d", "x.conf"))
        assert pv._refuse_symlinks(ws) == "nginx/conf.d/x.conf"
        calls = []
        real = pv._docker_run
        pv._docker_run = lambda **kw: calls.append(kw) or (0, "ok")
        try:
            results = pv._run_all(ws)
        finally:
            pv._docker_run = real
        assert calls == [], "no container may start on a workspace holding a symlink"
        assert results[0]["name"] == "symlinks" and results[0]["code"] != 0
        assert "nginx/conf.d/x.conf" in results[0]["output"]

def test_symlinked_directory_is_refused():
    with tempfile.TemporaryDirectory() as ws:
        os.makedirs(os.path.join(ws, "nginx"))
        os.symlink("/", os.path.join(ws, "nginx", "snippets"))
        assert pv._refuse_symlinks(ws) == "nginx/snippets"

def test_check_containers_are_hardened():
    kw = pv._check_kwargs()
    assert kw["network_mode"] == "none" and kw["cap_drop"] == ["ALL"]
    assert kw["read_only"] is True and kw["user"] == "65534:65534"
    assert "no-new-privileges" in " ".join(kw["security_opt"])
    # every container-run check gets them (assert via a fake _docker_run in _run_all,
    # as test_pr_scripts_only_run_in_sandbox does): for each call whose image is
    # IMG_NGINX or IMG_PROMETHEUS, kw["network_mode"] == "none" and kw["cap_drop"] == ["ALL"]

def test_clone_uses_pull_ref_and_checks_sha():
    # fake _docker_run recording the clone call; pr = {"repo": "o/r", "number": 7,
    # "head_ref": "main", "head_sha": "abc", ...}
    # assert "refs/pull/7/head" appears in the clone command and "--branch main" does not;
    # assert a run whose checked-out HEAD != head_sha yields a "clone" result with code != 0
```

Écrire les deux derniers tests en entier sur le modèle de `test_pr_scripts_only_run_in_sandbox` (monkeypatch de `pv._docker_run`, `flow_run` et `_token`).

- [ ] **Step 2: Lancer et constater l'échec**

Run: `TEST_ONLY=unit make test` (ou directement la commande en tête de `test_pr_validation.py`)
Expected: FAIL, `AttributeError: module 'pr_validation' has no attribute '_refuse_symlinks'`

- [ ] **Step 3: Implémenter**
  - `_refuse_symlinks` comme décrit ; `_run_all` l'appelle en premier et renvoie `[{"name": "symlinks", "code": 1, "output": f"symlink not allowed in a PR: {path}"}]` sans lancer de conteneur.
  - `_checks()` et la boucle de `_run_all` passent `**_check_kwargs()` à `_docker_run` ; `_docker_run` garde `network_mode` venant de `hardening` (déjà le cas avec `{"network_mode": "bridge", **hardening}`). Vérifier à la main que `nginx -t` passe en `read_only` + user 65534 avec ces tmpfs (`make test` lance le vrai check, étape 4) ; ajuster les tmpfs si nginx réclame un autre chemin d'écriture (pid, `client_body_temp`).
  - Clone : `git init /work && git -C /work fetch --depth 1 <url> refs/pull/<n>/head && git -C /work checkout FETCH_HEAD`, puis comparer `git rev-parse HEAD` à `pr["head_sha"]` ; en cas d'écart, résultat `clone` en échec. Supprimer `clone_url` inutilisé de `list_open_prs` ou s'en servir ; garder le masquage du token.
  - Le `glob` de `_check_json_yaml` n'a plus besoin de garde à part : `_refuse_symlinks` passe avant.

- [ ] **Step 4: Lancer les tests**

Run: `make test`
Expected: `ok    prefect/flows/test_pr_validation.py` et les checks `nginx -t` / `promtool` du bloc 2 toujours verts.

- [ ] **Step 5: Commit** — `fix(pr-validation): refuse symlinked clones, harden check containers, clone the PR head`

---

### Task 2: Garde-fou statique + retrait des ports publiés sur `0.0.0.0`

Constat : élevée n°3. `docker-compose.data.yml:59-61,113-115,142-143`, `docker-compose.postgres.yml:82-84,104-105`, `docker-compose.grafana.yml:100-101`.

**Files:**
- Create: `scripts/test_security_guards.py` (stdlib + pyyaml ; une fonction `test_*` par garde, un `main` qui les appelle toutes et sort en 1 au premier `AssertionError`, comme `scripts/test_portail_vhost.py`)
- Modify: `scripts/test.sh` (nouveau bloc `== security guards (compose exposure, vhosts, squid, policies, workflows)` lancé par `uv run -q --no-project --with pyyaml python scripts/test_security_guards.py`)
- Modify: les trois compose ci-dessus
- Docs: `CLAUDE.md` § « Single-host layout » (la phrase « Host-port collisions were removed » doit être vraie)

**Interfaces:**
- Produces: `scripts/test_security_guards.py`, que les tâches 3 à 8 et 10 complètent avec leurs propres `test_*`. Helper `compose_services() -> dict[str, tuple[str, dict]]` (nom de service → (fichier, définition)) sur `docker-compose*.yml` à la racine.

- [ ] **Step 1: Test qui échoue** — `test_only_edge_services_publish_ports` :
  - autorisés à avoir `ports:` : `nginx`, `dns`, `portainer`, `s3` ; tous les autres services de tous les `docker-compose*.yml` racine → aucun `ports:` (exclure `docker-compose.colima.yml`, `docker-compose.dev.yml` et `docker-compose.runners.yml` seulement s'ils publient déjà quelque chose de documenté : vérifier et lister l'exception avec sa raison dans le test).
  - pour `dns`, `portainer`, `s3` : chaque entrée commence par `${LAN_IP` (jamais un port nu). Pour `nginx` : seules `80:80`, `443:443` et `7777` (Moria, public voulu) peuvent être nues.
- [ ] **Step 2:** `python3 scripts/test_security_guards.py` → FAIL en nommant `pgadmin`, `postgres-exporter`, `rabbitmq`, `ntfy`, `grafana`, `s3`.
- [ ] **Step 3:** Supprimer ces `ports:` ; pour `s3`, `"${LAN_IP:?Set LAN_IP in .env}:8333:8333"` (les clients LAN et le proxy dev l'atteignent sur `data.famillelallier.net:8333`) et retirer `9324`. Vérifier que `monitoring/prometheus/prometheus.yml` scrape bien `s3:9324`, `rabbitmq:15692`, `postgres-exporter:9187` par nom (déjà le cas l.22/51/55) et que les vhosts `pgadmin.conf`, `grafana.conf`, `rabbitmq.conf`, `ntfy.conf` visent le nom du service et non `LAN_IP`.
- [ ] **Step 4:** `make test` → `ok    scripts/test_security_guards.py`, et `compose config` du bloc 2 vert.
- [ ] **Step 5: Commit** — `fix(compose): stop publishing backend ports on 0.0.0.0; guard it in make test`

---

### Task 3: `proxy.conf` et TLS

Constats : la note de la moyenne n°6 (`X-Forwarded-For` ajouté à celui du client, que Keycloak croit) et la faible TLS.

**Files:**
- Modify: `nginx/snippets/proxy.conf:3`, `nginx/snippets/ssl.conf:5`
- Test: `scripts/test_security_guards.py`

- [ ] **Step 1: Test** — `test_proxy_snippet_overwrites_xff` : `proxy.conf` contient `proxy_set_header X-Forwarded-For $remote_addr;` et pas `$proxy_add_x_forwarded_for`. `test_tls_ciphers_are_aead_pfs` : la valeur de `ssl_ciphers` ne contient ni `HIGH` ni `CBC`, chaque suite contient `ECDHE` et (`GCM` ou `CHACHA20`).
- [ ] **Step 2:** FAIL sur les deux.
- [ ] **Step 3:** `X-Forwarded-For $remote_addr` (NGINX est le bord du LAN, il n'y a pas de proxy devant) ; `ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305;` (Mozilla intermediate) et `ssl_prefer_server_ciphers off;`. Pas de HSTS ici (voir Global Constraints).
- [ ] **Step 4:** `make test` (le `nginx -t` du bloc 2 doit passer).
- [ ] **Step 5: Commit** — `fix(nginx): overwrite X-Forwarded-For at the edge; AEAD/PFS ciphers only`

---

### Task 4: Jarvis `/api/` derrière oauth2-proxy, redirection restreinte

Constats : élevée n°4 (`nginx/conf.d/jarvis.conf:72-93`) et faible `OAUTH2_PROXY_WHITELIST_DOMAINS: .famillelallier.net` (`docker-compose.auth.yml:46`).

**Files:**
- Modify: `nginx/conf.d/jarvis.conf`, `docker-compose.auth.yml:46`
- Test: `scripts/test_security_guards.py`
- Docs: retirer le paragraphe « KNOWN GAP » du vhost ; `keycloak/CLAUDE.md` si la passerelle Jarvis y est décrite.

- [ ] **Step 1: Test** — `test_jarvis_api_is_gated` : dans le bloc `location /api/` (extraire par accolades, en ignorant les lignes commentées), il y a une directive active `auth_request /oauth2/auth;`, **pas** d'`error_page 401` (une API et un WebSocket doivent recevoir 401, pas une redirection HTML : Review Focus n°4), et `proxy_set_header X-User $auth_user;` + `proxy_set_header X-Email $auth_email;` **après** l'`include …proxy.conf` (le dernier `proxy_set_header` d'un nom gagne sur le client). `test_jarvis_redirect_whitelist` : la valeur de `OAUTH2_PROXY_WHITELIST_DOMAINS` de l'oauth2-proxy Jarvis ne commence pas par `.` et ne contient que `jarvis.famillelallier.net` et `jarvis.infra.famillelallier.net`.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Activer `auth_request`, `auth_request_set` des deux variables, les deux `proxy_set_header` en fin de bloc ; gros `proxy_buffer_size` comme sur `/`. `WHITELIST_DOMAINS: jarvis.famillelallier.net,jarvis.infra.famillelallier.net`.
- [ ] **Step 4:** `make test`.
- [ ] **Step 5: Commit** — `fix(jarvis): gate /api/ behind oauth2-proxy; narrow the redirect whitelist`

---

### Task 5: Liste de refus du vhost LiteLLM

Constat : faible n°4 (`nginx/conf.d/litellm.conf:25`).

**Files:**
- Modify: `nginx/conf.d/litellm.conf:21-27`
- Test: `scripts/test_litellm_routes.py` (existant, lancé l.88-93 de `test.sh`)
- Docs: `CLAUDE.md` § `presidio-*`, phrase « Gemini-native `/v1beta/...:generateContent` and the provider pass-through prefixes run no hook » : la corriger (en 1.108 ils passent par le hook et `cloud_pii` les refuse ; NGINX les ferme aussi par défense en profondeur).

- [ ] **Step 1: Test** — dans `test_litellm_routes.py`, ces chemins doivent tomber dans la location 403 : `/models/gemini-pro:generateContent`, `/models/x:streamGenerateContent`, `/openai_passthrough/v1/chat`, `/vllm/x`, `/azure_ai/x`, `/eu.assemblyai/x`, `/openrouter/x`, `/watsonx/x`, `/milvus/x`, `/nvidia_nim/x`, `/fal_ai/x`, `/gigachat/x`, `/cursor/x`, et `/V1BETA/x` (casse). Réutiliser le mécanisme du fichier pour faire correspondre un chemin à une location.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Passer la location en `~*` et ajouter ces préfixes, plus une location `~* ^/models/[^/]+:` qui renvoie 403.
- [ ] **Step 4:** `make test`.
- [ ] **Step 5: Commit** — `fix(litellm): close the remaining provider pass-through routes at the vhost`

---

### Task 6: Sessions dev — LiteLLM sur un listener dédié

Constat : moyenne n°5 (`dev/egress/squid.conf:24,37`) : `CONNECT litellm…:443` ouvre un tunnel vers tous les vhosts.

**Files:**
- Modify: `nginx/conf.d/litellm.conf` (`listen 4443 ssl;` dans le même `server`), `docker-compose.yml` (nginx : `"${LAN_IP:?Set LAN_IP in .env}:4443:4443"`), `dev/egress/squid.conf` (`acl llm_port port 4443`, `http_access allow llm CONNECT llm_port`), `dev/cli/src/config.rs:46` (exemple d'URL en `:4443`), `scripts/dev-isolation-check.sh` (nouveau cas)
- Test: `scripts/test_security_guards.py`
- Docs: `CLAUDE.md` § « Dev sessions » (« The only way out is the proxy ») et README « Dev sessions » : l'URL LiteLLM des sessions devient `https://litellm.infra.famillelallier.net:4443`.

- [ ] **Step 1: Test** — `test_llm_listener_is_dedicated` : dans tous les `nginx/conf.d/*.conf`, exactement un bloc `server` a `listen 4443`, et c'est celui dont `server_name` est `litellm.infra.famillelallier.net` (sur ce port, tout `Host` aboutit donc à LiteLLM). `test_squid_llm_rule` : la ligne `http_access allow llm …` utilise une ACL de port qui vaut `4443`, et aucune règle `allow` ne combine `llm` avec `tls_port` (Review Focus n°3 : `:443` tombe ensuite sur `deny !allowed`, car `llm` n'est pas dans `allowed`).
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Appliquer les modifications des fichiers ci-dessus. Dans `dev-isolation-check.sh`, ajouter : `CONNECT litellm.infra.famillelallier.net:443` refusé (403 de squid) et, à travers `:4443`, `Host: portainer.infra.famillelallier.net` renvoie la réponse de LiteLLM (pas celle de Portainer : vérifier un en-tête ou un corps propre à LiteLLM, p. ex. `GET /health/liveliness`).
- [ ] **Step 4:** `make test` ; `make dev-test` si le CLI Rust a changé.
- [ ] **Step 5: Commit** — `fix(dev): reach LiteLLM through a dedicated nginx listener, not the shared :443`

---

### Task 7: Keycloak — protection contre la force brute

Constat : moyenne n°6 (`bruteForceProtected` absent des quatre realms).

**Files:**
- Modify: `keycloak/realm-import/{infra,jarvis,ea,nurse}-realm.json`
- Create: `scripts/keycloak-harden.sh` (sur le modèle de `scripts/keycloak-ea-approver.sh` : `kcadm` via `docker exec -i keycloak-keycloak-1`), cible `make keycloak-harden` dans le `Makefile` (avec `check-env`, comme `keycloak-ea-approver`)
- Test: `scripts/test_security_guards.py` (realms) + `scripts/test.sh` (script, avec le faux `kcadm` des l.170-226)
- Docs: `keycloak/CLAUDE.md` (étape propriétaire : `make keycloak-harden` une fois, car l'import ne met pas à jour un realm existant)

**Interfaces:**
- Produces: `scripts/keycloak-harden.sh` sans argument ; pour chaque realm de `master infra jarvis ea nurse` : `kcadm.sh update realms/<r> -s bruteForceProtected=true -s failureFactor=10 -s permanentLockout=false -s waitIncrementSeconds=60 -s maxFailureWaitSeconds=900 -s maxDeltaTimeSeconds=43200`. Idempotent. Sortie non nulle si un `update` échoue, en nommant le realm.

- [ ] **Step 1: Tests** — `test_realms_have_brute_force_protection` : chaque `keycloak/realm-import/*.json` a `bruteForceProtected: true` et `failureFactor` entre 5 et 10. Dans `test.sh`, un cas : avec le faux `kcadm`, `keycloak-harden.sh` appelle `update realms/<r>` pour les cinq realms avec `bruteForceProtected=true`.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Ajouter les clés aux JSON (mêmes valeurs que le script), écrire le script et la cible.
- [ ] **Step 4:** `make test`.
- [ ] **Step 5: Commit** — `fix(keycloak): brute-force protection in every realm, and a target for live realms`

---

### Task 8: Policy OpenBao `ea-deploy` sans `infra/env`

Constat : élevée n°2 (`openbao/policies/ea-deploy.hcl:10`).

**Files:**
- Modify: `openbao/policies/ea-deploy.hcl` (retirer la ligne `infra/data/env`, mettre l'en-tête à jour : `EA_DB_PASSWORD`, `EA_S3_SECRET_KEY`, `EA_DIGEST_S3_SECRET_KEY` sont maintenant **aussi** dans `infra/ea` ; `infra/env` les garde pour Infra)
- Test: `scripts/test_security_guards.py`
- Docs: `CLAUDE.md` § « Secrets (OpenBao) » (la phrase sur `ea-deploy`) ; README, section EA : étapes propriétaire dans l'ordre — (1) `make vault-cli args="kv patch -mount=infra ea EA_DB_PASSWORD=- …"` pour les trois clés, valeurs lues dans `infra/env` (par stdin, comme la recette `BACKUPS_SMB_PASSWORD`) ; (2) modifier le déploiement du dépôt EA pour lire ces trois clés dans `infra/ea` (PR dans EA, à merger **avant** l'étape 3) ; (3) `make vault-cli args="policy write ea-deploy -" < openbao/policies/ea-deploy.hcl` ; (4) révoquer le token EA, en créer un nouveau, mettre à jour le secret `BAO_TOKEN` du dépôt EA ; (5) vérifier qu'il reçoit 403 sur `…/v1/infra/data/env` (recette existante du README l.313).

- [ ] **Step 1: Test** — `test_no_app_policy_reads_infra_env` : aucun `openbao/policies/*.hcl` sauf, s'il existe, celui de l'Infra elle-même, n'a de `path "infra/data/env"` ni de chemin glob qui le couvre (`infra/data/*`, `infra/*`, `infra/+`).
- [ ] **Step 2:** FAIL sur `ea-deploy.hcl`.
- [ ] **Step 3:** Retirer la ligne, mettre à jour l'en-tête et les docs.
- [ ] **Step 4:** `make test`.
- [ ] **Step 5: Commit** — `fix(openbao): ea-deploy no longer reads infra/env`

---

### Task 9: Passerelle PII — champs non parcourus et alias local servi par le cloud

Constats : faibles n°4 et n°5 (`litellm/cloud_pii.py:172-200`, `litellm/pii_policy.py:37`).

**Files:**
- Modify: `litellm/cloud_pii.py`, `litellm/pii_policy.py`
- Test: `scripts/test_cloud_pii.py` (lancé contre le LiteLLM épinglé, `test.sh` l.130-139)
- Docs: `CLAUDE.md` § `presidio-*` (deux phrases : les champs ajoutés, et « un alias local doit être local sur chaque deployment du routeur, base comprise »)

**Interfaces:**
- Produces: `_schema_strings(obj, slots) -> None` — ajoute à `slots` (en strict, c'est-à-dire scanné puis refusé si une donnée personnelle y est trouvée, jamais masqué : modifier un schéma change le contrat) chaque chaîne d'un schéma JSON : `description`, `title`, `enum`, `const`, `default`, `examples`, récursivement dans `properties`, `items`, `anyOf`/`oneOf`/`allOf`, `$defs`.
- Produces: `deployments_all_local(model: str, deployments: list[dict]) -> bool` dans `pii_policy.py`, qui réutilise `_is_local` sur chaque `litellm_params`.

- [ ] **Step 1: Tests (requête vers `cloud-anthropic`, équipe `apps`)**
  - `functions=[{"name": "f", "description": "appeler Jean Tremblay 514-555-1234"}]` → la description est masquée comme celles de `tools` (même traitement que `_descriptions`).
  - un `enum` de schéma d'outil contenant un courriel → refus 400 ; le même schéma sans donnée personnelle passe inchangé.
  - `response_format.json_schema.schema.properties.x.description` avec un NAS → refus.
  - `stop=["Jean Tremblay"]` → refus ; `metadata={"user_id": "jean@exemple.ca"}` → refus.
  - un item de l'API Responses `{"type": "message", "content": "...", "name": "<NAS>"}` : sa clé `name` est scannée en strict.
  - Review Focus n°5 : routeur simulé où `qwen3.8:27b-mlx` a deux deployments, l'une `ollama_chat/…`, l'autre `anthropic/claude-…` → la requête est **masquée**, comme une requête cloud ; si toutes ses deployments sont locales, elle n'est pas masquée.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Dans `_slots`, ajouter `functions` (via `_descriptions`), `_schema_strings` sur les `parameters`/`input_schema` de `tools`/`functions` et sur `response_format`, `stop`, `metadata` (chaînes, en strict). Dans le hook, avant `decide`, si `model` est dans `local_models`, lire les deployments du routeur (`litellm.proxy.proxy_server.llm_router.get_model_list(model_name=model)`) ; si `deployments_all_local` est faux, ou si le routeur n'est pas disponible, traiter la requête comme cloud (fail closed).
- [ ] **Step 4:** `make test` → `ok    scripts/test_cloud_pii.py` et `test_pii_policy.py`.
- [ ] **Step 5: Commit** — `fix(cloud-pii): scan functions, schemas, stop and metadata; a local alias must be local on every deployment`

---

### Task 10: Actions GitHub épinglées par SHA, fichiers locaux ignorés

Constats : faible n°3 (`.github/workflows/deploy.yml:53`, `test.yml:30,34`) et fichiers non suivis.

**Files:**
- Modify: `.github/workflows/deploy.yml`, `.github/workflows/test.yml`, `.gitignore`
- Test: `scripts/test_security_guards.py`

- [ ] **Step 1: Test** — `test_actions_pinned_by_sha` : chaque `uses:` des workflows correspond à `^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$`, suivi d'un commentaire `# vX.Y.Z`. `test_local_artifacts_ignored` : `git check-ignore -q graphify-out/x pf_litellm.txt` réussit.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** Résoudre les SHA avec `gh api repos/actions/checkout/git/ref/tags/v5 --jq .object.sha` (si `object.type` vaut `tag`, déréférencer avec `gh api repos/actions/checkout/git/tags/<sha> --jq .object.sha`), même chose pour `astral-sh/setup-uv` `v10.3.0` ; écrire `uses: actions/checkout@<sha> # v5`. Ajouter `graphify-out/` et `pf_*.txt` à `.gitignore`. Ne pas supprimer les fichiers de l'utilisateur.
- [ ] **Step 4:** `make test`.
- [ ] **Step 5: Commit** — `fix(ci): pin actions by commit SHA; ignore local tool output`

---

### Task 11: Revue de la branche et PR en brouillon

- [ ] **Step 1:** `make test` complet, sortie `all passed`.
- [ ] **Step 2:** Revue de toute la branche (superpowers:requesting-code-review).
- [ ] **Step 3:** `git push -u origin fix/security-review-2026-12-06` et `gh pr create --draft`. La description liste, par constat, le correctif et les **étapes propriétaire** dans l'ordre :
  1. (tâche 8) d'abord la PR EA, puis la copie des trois clés, l'écriture de la policy, la rotation du token ;
  2. (tâche 7) `make keycloak-harden` après le déploiement ;
  3. (tâche 6) reconfigurer l'URL LiteLLM des sessions dev en `:4443` et relancer `scripts/dev-isolation-check.sh` ;
  4. (tâche 2) vérifier qu'aucun client LAN n'utilisait `:5050`, `:3000`, `:15672` ou `:8090` en direct.

  Terminer par `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

## Hors de ce plan (décision du propriétaire)

- **URI de redirection `localhost` des clients `ea-spa`, `darkangel-spa`, `nurse`** : les retirer casse le dev local contre le Keycloak de prod ; PKCE S256 limite le risque.
- **Restreindre `/admin` et `/realms/master` par IP** : sous Docker Desktop, l'adresse source vue par NGINX n'est peut-être pas celle du client (cf. DNS dans `CLAUDE.md`) ; à vérifier dans les logs NGINX avant d'écrire un `allow`.
- **HSTS** : nécessite un `add_header` qui ferait perdre `X-Trace-Id` sur chaque vhost ; à traiter avec ce header.
- **Image du runner non épinglée** : risque déjà accepté dans `CLAUDE.md`.
