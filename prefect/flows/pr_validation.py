"""Nightly validation of this repo's open pull requests.

Why this lives in Prefect and not in GitHub Actions: a GitHub-hosted runner
cannot reach `infra-net`, the Docker daemon this stack runs on, or anything on
the LAN. Prefect is already on that machine, so it is the only scheduler that
can eventually bring the stack up for real. This flow does not do that yet --
it runs the file-level checks -- but it establishes the plumbing the smoke
test will reuse: a workspace the nested containers can see, a clone step, and
a single upserted comment per PR.

How a run works, per open PR:

  1. clone the PR's head into $WORKSPACE_ROOT/pr-<n>-<run> (in a container,
     like every check)
  2. render a throwaway .env, seal key and certs into it
     (scripts/ci-fake-env.sh, from the PR's own checkout, so a PR that breaks
     that script fails here -- but run in a sandbox container, never in this
     process: see _sandbox_kwargs)
  3. run each check, most of them in the same image the real service uses
  4. post or update one comment on the PR

The load-bearing detail is WORKSPACE_ROOT. Checks run as sibling containers,
so their `-v <path>:/repo` is resolved by the *daemon*, against the host
filesystem -- not against this container's. A clone written to an ordinary
temp dir in here would be invisible to them, and Docker would silently
auto-create an empty directory in its place (the same trap `${INFRA_DIR}`
exists for, see "Portainer-managed stack" in CLAUDE.md). Mounting the
workspace at *the same path* inside and outside makes the two agree with no
translation. Consequence: this flow assumes prefect-flows and the daemon share
a filesystem. It does not work against a remote DOCKER_HOST.

Setup, once:
  - docker socket + workspace mount on prefect-flows (docker-compose.platform.yml)
  - a Secret block `infra-ci-github-token` (a PAT with pull_requests:write),
    created in the Prefect UI
"""

from __future__ import annotations

import json
import os
import shutil
import base64
import io
import tarfile
import urllib.request
from typing import Any

from prefect import flow, task
from prefect.blocks.system import Secret
from prefect.runtime import flow_run

# Bind-mounted from the host at this same path (see the module docstring).
WORKSPACE_ROOT = "/tmp/infra-ci"

GITHUB_API = "https://api.github.com"

# Lets a later run find the comment it wrote last time instead of stacking a
# new one on every night's run. Invisible in the rendered comment.
COMMENT_MARKER = "<!-- infra-pr-validation -->"

# IMG_NGINX and IMG_PROMETHEUS mirror the pins in docker-compose.yml (nginx) and docker-compose.monitoring.yml (prometheus): a check that
# stops matching the image the stack deploys is worse than none. Bump them
# together with the compose file -- Renovate does not touch this file. The
# rest are throwaway tooling containers and follow their tag, except
# shellcheck: a new release adds rules (0.12.0's SC2337 failed every PR on
# untouched scripts), so it is pinned and moved on purpose.
IMG_GIT = "alpine/git:latest"
IMG_SHELLCHECK = "koalaman/shellcheck-alpine:v0.11.0@sha256:9955be09ea7f0dbf7ae942ac1f2094355bb30d96fffba0ec09f5432207544002"
IMG_DOCKER_CLI = "docker:28-cli"
IMG_NGINX = "nginx:1.31.5-alpine-otel@sha256:bae73de6d7d335de5fd156db9e53db5cfa3b74164aa350ebb1a36853ae197b5b"
# Runs the PR's own scripts (see _sandbox_kwargs): bash, openssl and coreutils, and it is
# already deployed (postgres, the backup flow's pg_dumpall), so same pin as docker-compose.postgres.yml.
IMG_SANDBOX = "pgvector/pgvector:0.8.6-pg18-bookworm@sha256:2ba9ca5f2e7daa0f0e7723cba1ee9167bab54efd3640516a44ac1a928dd67e7a"
IMG_PROMETHEUS = "prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996"


def _token() -> str:
    """The PAT, loaded inside each task that needs it rather than passed
    between tasks, so it is never recorded as a task parameter."""
    return Secret.load("infra-ci-github-token").get()


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------


def _gh(path: str, token: str, method: str = "GET", body: dict | None = None) -> Any:
    """One GitHub REST call, stdlib only."""
    url = path if path.startswith("http") else f"{GITHUB_API}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


# --------------------------------------------------------------------------
# Docker
# --------------------------------------------------------------------------


def _docker_run(
    image: str,
    command: list[str],
    volumes: dict[str, dict[str, str]],
    working_dir: str | None = None,
    user: str | None = None,
    entrypoint: str | None = None,
    timeout: int = 600,
    **hardening: Any,
) -> tuple[int, str]:
    """Run one container to completion; return (exit code, combined output).

    create/start/wait/logs rather than containers.run() because run() raises on
    a non-zero exit and hands back only stderr -- and here a non-zero exit is
    the normal, interesting outcome that has to be reported with its full
    output, not an exception.
    """
    import docker  # installed by EXTRA_PIP_PACKAGES; imported late so importing this module never needs it

    client = docker.from_env()
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        client.images.pull(image)

    container = client.containers.create(
        image=image,
        command=command,
        volumes=volumes,
        working_dir=working_dir,
        user=user,
        entrypoint=entrypoint,
        **{"network_mode": "bridge", **hardening},
    )
    try:
        container.start()
        try:
            status = container.wait(timeout=timeout)
        except Exception:  # noqa: BLE001 - docker-py raises a requests timeout; either way, stop it
            container.kill()
            return 124, f"timed out after {timeout}s"
        logs = container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        return int(status.get("StatusCode", 1)), logs
    finally:
        try:
            container.remove(force=True)
        except Exception:  # noqa: BLE001 - a leaked container must not fail the check
            pass


def _sandbox_kwargs(workspace: str, command: list[str]) -> dict[str, Any]:
    """The container that runs a script taken from the PR under test.

    The flow holds the Docker socket and its secrets, so a PR's own
    scripts must never run in it: anyone who can open a PR would run code on
    the daemon at 03:00 without a merge. Here they get no network, no
    environment, no socket, a read-only clone, tmpfs only (no writable host
    mount: output leaves on stdout, size-capped), and hard limits.
    """
    return {
        "image": IMG_SANDBOX,
        "entrypoint": "bash",
        "command": ["-c", *command],
        "working_dir": "/repo",
        "user": f"{os.getuid()}:{os.getgid()}",
        "volumes": {
            workspace: {"bind": "/repo", "mode": "ro"},
        },
        "network_mode": "none",
        "read_only": True,
        "tmpfs": {"/work": "rw,nosuid,nodev,size=256m,mode=1777", "/tmp": "rw,nosuid,nodev,size=64m,mode=1777"},
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "mem_limit": "512m",
        "pids_limit": 256,
        "nano_cpus": 1_000_000_000,
        "timeout": 120,
    }


# What ci-fake-env.sh generates, and the only paths taken back from its output.
_GENERATED = (".env", ".runner.env", "openbao", "certs")


_TAR_BEGIN, _TAR_END = "===GEN-TAR-BEGIN===", "===GEN-TAR-END==="
_TAR_MAX = 4_000_000  # bytes of base64 taken from the sandbox's stdout


def _adopt_generated(workspace: str, logs: str) -> str:
    """Put the sandbox's generated files into the workspace; return the logs
    without the tar.

    The tar arrives base64 on stdout between markers, which is untrusted
    output: only regular files and directories under _GENERATED are
    extracted, and what the clone already has at those paths is removed
    first, so a symlink committed by the PR (.env -> /etc/...) cannot redirect
    the write.
    """
    head, _, rest = logs.partition(_TAR_BEGIN)
    blob, _, _ = rest.partition(_TAR_END)
    raw = base64.b64decode("".join(blob.split())[:_TAR_MAX])
    for name in _GENERATED:
        path = os.path.join(workspace, name)
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:  # "r:" = uncompressed only
        members = [
            m
            for m in tar.getmembers()
            if (m.isreg() or m.isdir())
            and os.path.normpath(m.name).split(os.sep)[0] in _GENERATED
            and not os.path.isabs(m.name)
            and ".." not in m.name.split("/")
        ]
        if len(members) > 100 or sum(m.size for m in members) > 10_000_000:
            raise ValueError("sandbox output too large")
        tar.extractall(workspace, members=members, filter="data")
    return head


def _check_kwargs() -> dict[str, Any]:
    """Hardening shared by the container-run checks (nginx -t, promtool...):
    they read the PR's files, so they get no network, no capabilities, a
    read-only root and an unprivileged user."""
    return {
        "network_mode": "none",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "read_only": True,
        "tmpfs": {
            "/tmp": "size=16m,mode=1777",
            "/var/cache/nginx": "size=16m,mode=1777",
            "/var/run": "size=1m,mode=1777",
            "/var/log/nginx": "size=4m,mode=1777",
        },
        "user": "65534:65534",
        "mem_limit": "512m",
        "pids_limit": 256,
    }


def _refuse_symlinks(workspace: str) -> str | None:
    """First path (relative) in the clone that is a symlink, else None.

    The checks bind-mount subpaths of the clone, and the daemon resolves a
    committed link against the host, so a link could expose host files in a
    check's output (posted on the PR). Any link anywhere refuses the run.
    """
    for root, dirs, files in os.walk(workspace, followlinks=False):
        for name in sorted(dirs + files):
            path = os.path.join(root, name)
            if os.path.islink(path):
                return os.path.relpath(path, workspace)
    return None


def _make_world_readable(workspace: str) -> None:
    """The checks run as uid 65534 but the flow (root) extracted the generated
    files, some 0600 (certs/infra.key, seal.key). The workspace holds only
    throwaway fake secrets, so open it up. Never follows links."""
    for root, dirs, files in os.walk(workspace, followlinks=False):
        for name in dirs:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o755)
        for name in files:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o444)
    os.chmod(workspace, os.stat(workspace).st_mode | 0o755)


def _checks(workspace: str) -> list[dict[str, Any]]:
    """The container-run checks, as data.

    Each one mounts the workspace the way the real service mounts the repo, so
    a check exercises the same paths the deployed container would see -- that
    is the whole point of running `nginx -t` in the pinned nginx image rather than
    in some generic linter image.
    """
    ro = lambda path: {"bind": path, "mode": "ro"}  # noqa: E731

    return [
        {
            "name": "shellcheck",
            "image": IMG_SHELLCHECK,
            "command": [
                "sh",
                "-c",
                "shellcheck -x --source-path=SCRIPTDIR -S warning scripts/*.sh postgres/initdb/*.sh",
            ],
            "working_dir": "/repo",
            "volumes": {workspace: ro("/repo")},
        },
        {
            # Catches a ${VAR:?} with nothing behind it and a malformed
            # service block -- the two ways a deploy dies before any container
            # starts. Every compose project: portainer's and the dev plumbing
            # are separate, and a session's file is filled in by the devbox
            # CLI (dummy values here).
            "name": "compose config",
            "image": IMG_DOCKER_CLI,
            "command": [
                "sh",
                "-c",
                "docker compose --env-file .env -f docker-compose.yml config -q && "
                "docker compose --env-file .env -f docker-compose.postgres.yml config -q && "
                "docker compose --env-file .env -f docker-compose.dns.yml config -q && "
                "docker compose --env-file .env -f docker-compose.openbao.yml config -q && "
                "docker compose --env-file .env -f docker-compose.data.yml config -q && "
                "docker compose --env-file .env -f docker-compose.monitoring.yml config -q && "
                "docker compose --env-file .env -f docker-compose.grafana.yml config -q && "
                "docker compose --env-file .env -f docker-compose.auth.yml config -q && "
                "docker compose --env-file .env -f docker-compose.platform.yml config -q && "
                "docker compose --env-file .env -f docker-compose.mcp.yml config -q && "
                "docker compose --env-file .env -f docker-compose.portainer.yml config -q && "
                "docker compose --env-file .runner.env -f docker-compose.runners.yml config -q && "
                "docker compose --env-file .env -f docker-compose.dev.yml config -q && "
                "SESSION=x REPO_URL=x GH_TOKEN=x SSH_PUBKEYS=x S3_ACCESS_KEY=x S3_SECRET_KEY=x "
                "docker compose --env-file /dev/null -f dev/session.compose.yml config -q",
            ],
            "working_dir": "/repo",
            # `config -q` only parses the files: no daemon, so no socket (the
            # files are the PR's).
            "volumes": {workspace: ro("/repo")},
        },
        {
            # The highest-value check in this repo: every `make up`
            # force-recreates nginx, so a typo in a new vhost takes down all
            # ingress at deploy time rather than at review time.
            "name": "nginx -t",
            "image": IMG_NGINX,
            "command": ["nginx", "-t"],
            "working_dir": None,
            "volumes": {
                f"{workspace}/nginx/nginx.conf": ro("/etc/nginx/nginx.conf"),
                f"{workspace}/nginx/conf.d": ro("/etc/nginx/conf.d"),
                f"{workspace}/nginx/stream.d": ro("/etc/nginx/stream.d"),
                f"{workspace}/nginx/snippets": ro("/etc/nginx/snippets"),
                f"{workspace}/certs": ro("/etc/nginx/certs"),
            },
        },
        {
            # Mounted at /etc/prometheus, not /repo: prometheus.yml names its
            # file_sd targets by their in-container absolute path, and promtool
            # checks that those files exist.
            "name": "promtool",
            "image": IMG_PROMETHEUS,
            "command": ["check", "config", "/etc/prometheus/prometheus.yml"],
            "working_dir": None,
            "entrypoint": "promtool",
            "volumes": {
                f"{workspace}/monitoring/prometheus/prometheus.yml": ro(
                    "/etc/prometheus/prometheus.yml"
                ),
                f"{workspace}/monitoring/prometheus/targets": ro("/etc/prometheus/targets"),
            },
        },
    ]


# --------------------------------------------------------------------------
# Checks that need no container
# --------------------------------------------------------------------------


def _check_json_yaml(workspace: str) -> tuple[int, str]:
    """Grafana dashboards and Keycloak realms are JSON that nothing parses
    until the container boots: a broken dashboard leaves Grafana up and simply
    missing it, with the error buried in its log."""
    import glob

    import yaml

    problems: list[str] = []
    checked = 0

    patterns_json = [
        "monitoring/grafana/provisioning/dashboards/json/*.json",
        "keycloak/realm-import/*.json",
    ]
    patterns_yaml = ["monitoring/**/*.yml", "*.yml"]

    for pattern in patterns_json:
        for path in sorted(glob.glob(os.path.join(workspace, pattern))):
            checked += 1
            try:
                with open(path, encoding="utf-8") as handle:
                    json.load(handle)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{os.path.relpath(path, workspace)}: {exc}")

    for pattern in patterns_yaml:
        for path in sorted(glob.glob(os.path.join(workspace, pattern), recursive=True)):
            checked += 1
            try:
                with open(path, encoding="utf-8") as handle:
                    list(yaml.safe_load_all(handle))
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{os.path.relpath(path, workspace)}: {exc}")

    if problems:
        return 1, "\n".join(problems)
    return 0, f"{checked} JSON/YAML files parse"


def _check_env_script(workspace: str) -> tuple[int, str]:
    """The repo's own preflight, run against the .env ci-fake-env.sh just
    rendered. It asserts that every key .env.example defines is present and
    correctly shaped, which is exactly what a PR adding a service forgets.
    Sandboxed: the script is the PR's."""
    code, out = _docker_run(
        **_sandbox_kwargs(workspace, ["SKIP_DOCKER_CHECK=1 bash scripts/check-env.sh"])
    )
    return code, out.strip() or "ok"


def _run_all(workspace: str) -> list[dict[str, Any]]:
    """Prepare a checked-out workspace and run every check against it.

    Shared by run_checks and scripts/test.sh (`make test`), so the nightly PR
    comment and a local run execute exactly the same steps. The workspace keeps
    its throwaway .env / seal key / certs afterwards; cleanup is the caller's.
    """
    results: list[dict[str, Any]] = []

    link = _refuse_symlinks(workspace)
    if link is not None:
        return [{"name": "symlinks", "code": 1, "output": f"symlink not allowed in a PR: {link}"}]

    # Throwaway .env / seal key / certs, from the PR's own copy of the
    # script -- so a PR that breaks it fails right here. It runs on a copy of
    # the clone inside the sandbox; only what it generated comes back.
    code, out = _docker_run(
        **_sandbox_kwargs(
            workspace,
            [
                "cp -r /repo/. /work/ && cd /work && "
                "CI_FAKE_ENV_FORCE=1 bash scripts/ci-fake-env.sh /work && "
                f"echo {_TAR_BEGIN} && "
                "tar -cf - .env .runner.env openbao/seal.key $(ls -d certs 2>/dev/null) | base64 | head -c 4000000 && "
                f"echo && echo {_TAR_END}"
            ],
        )
    )
    if code == 0:
        out = _adopt_generated(workspace, out)
    results.append({"name": "prepare workspace", "code": code, "output": out.strip()})
    if code != 0:
        return results

    # The sandbox controls the tar adopted above: look for links again.
    link = _refuse_symlinks(workspace)
    if link is not None:
        return [{"name": "symlinks", "code": 1, "output": f"symlink not allowed in a PR: {link}"}]
    _make_world_readable(workspace)

    for name, fn in (
        ("check-env", _check_env_script),
        ("json/yaml", _check_json_yaml),
    ):
        code, out = fn(workspace)
        results.append({"name": name, "code": code, "output": out})

    for check in _checks(workspace):
        # promtool is a second binary in the prometheus image. It has to replace
        # the entrypoint: prepended to the command it would run as
        # `prometheus promtool ...` and fail on the argument.
        code, out = _docker_run(
            image=check["image"],
            command=check["command"],
            volumes=check["volumes"],
            working_dir=check.get("working_dir"),
            entrypoint=check.get("entrypoint"),
            **_check_kwargs(),
        )
        results.append({"name": check["name"], "code": code, "output": out})

    return results


# --------------------------------------------------------------------------
# Flow
# --------------------------------------------------------------------------


@task
def list_open_prs(repo: str) -> list[dict[str, Any]]:
    prs = _gh(f"/repos/{repo}/pulls?state=open&per_page=50", _token())
    selected = [
        {
            "repo": repo,
            "number": pr["number"],
            "title": pr["title"],
            "head_sha": pr["head"]["sha"],
            "head_ref": pr["head"]["ref"],
        }
        for pr in prs
        if not pr.get("draft")
    ]
    print(f"{len(selected)} open non-draft PR(s) on {repo}")
    return selected


@task(retries=1, retry_delay_seconds=120, timeout_seconds=1500)
def run_checks(pr: dict[str, Any]) -> dict[str, Any]:
    run_id = str(flow_run.id)
    workspace = os.path.join(WORKSPACE_ROOT, f"pr-{pr['number']}-{run_id}")

    token = _token()

    try:
        os.makedirs(workspace, exist_ok=True)

        # The clone runs in a container like every check -- as this process's
        # uid, or the checkout lands owned by someone else and the steps below
        # cannot write .env into it.
        # The PR's own ref, not its branch name: for a fork, `--branch <ref>`
        # on the base repo would clone an unrelated (or no) branch.
        clone_url = f"https://x-access-token:{token}@github.com/{pr['repo']}.git"
        script = (
            "git init -q /work && "
            f"git -C /work fetch -q --depth 1 \"$0\" refs/pull/{int(pr['number'])}/head && "
            "git -C /work checkout -q FETCH_HEAD && "
            "git -C /work rev-parse HEAD"
        )
        code, out = _docker_run(
            image=IMG_GIT,
            entrypoint="sh",
            command=["-c", script, clone_url],
            volumes={workspace: {"bind": "/work", "mode": "rw"}},
            user=f"{os.getuid()}:{os.getgid()}",
        )
        # relies on rev-parse being the last line of output
        if code == 0 and out.strip().splitlines()[-1:] != [pr["head_sha"]]:
            code, out = 1, f"fetched head does not match {pr['head_sha']}:\n{out}"
        if code != 0:
            # Never let a token reach a task log or a PR comment.
            out = out.replace(token, "***")
            return {
                "pr": pr,
                "results": [{"name": "clone", "code": code, "output": out}],
            }

        # The clone URL carries the token and git stores it in .git/config,
        # which the sandbox could read and print into the PR comment.
        shutil.rmtree(os.path.join(workspace, ".git"), ignore_errors=True)
        return {"pr": pr, "results": _run_all(workspace)}
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


@task(retries=2, retry_delay_seconds=60)
def post_report(outcome: dict[str, Any]) -> None:
    token = _token()
    pr = outcome["pr"]
    results = outcome["results"]
    failed = [r for r in results if r["code"] != 0]

    header = (
        f"{COMMENT_MARKER}\n"
        f"### {'❌' if failed else '✅'} Validation infra — `{pr['head_sha'][:7]}`\n\n"
        f"| check | résultat |\n|---|---|\n"
    )
    rows = ""
    for r in results:
        verdict = "✅" if r["code"] == 0 else f"❌ (exit {r['code']})"
        rows += f"| `{r['name']}` | {verdict} |\n"
    details = ""
    for r in failed:
        body = r["output"][-3000:] or "(aucune sortie)"
        details += f"\n<details><summary><code>{r['name']}</code></summary>\n\n```\n{body}\n```\n\n</details>\n"

    footer = "\n<sub>Posté par le flow Prefect <code>pr-validation</code>.</sub>"
    comment = header + rows + details + footer

    existing = _gh(f"/repos/{pr['repo']}/issues/{pr['number']}/comments?per_page=100", token)
    mine = next((c for c in existing if COMMENT_MARKER in (c.get("body") or "")), None)

    if mine:
        _gh(
            f"/repos/{pr['repo']}/issues/comments/{mine['id']}",
            token,
            method="PATCH",
            body={"body": comment},
        )
    else:
        _gh(
            f"/repos/{pr['repo']}/issues/{pr['number']}/comments",
            token,
            method="POST",
            body={"body": comment},
        )

    if failed:
        raise RuntimeError(
            f"PR #{pr['number']}: {len(failed)} check(s) en échec — "
            + ", ".join(r["name"] for r in failed)
        )


@flow(name="pr-validation", log_prints=True)
def pr_validation(repo: str = "nicolaslallier/Infra") -> list[Any]:
    prs = list_open_prs(repo)
    outcomes = run_checks.map(prs)
    reports = post_report.map(outcomes)
    reports.wait()
    # Returning every state marks the run Failed if any PR's checks or report
    # did not complete, while each red PR is still its own failed task run.
    return [f.state for f in (*outcomes, *reports)]
