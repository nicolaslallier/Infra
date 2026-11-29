"""Tests for the read-only homelab inventory (inventory/inventory.py, inventory/server.py).

Against a stub Portainer on loopback; also guards the source (GET only, never one container's
inspect), the compose service (key in a read-only file, no socket, no capability) and the vhost.

Run: uv run -q --no-project --with pyyaml python scripts/test_homelab_inventory.py
"""
import ast
import glob
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "inventory"))
import inventory  # noqa: E402
import server  # noqa: E402

server.log.setLevel("CRITICAL")  # the stub environment 9 is unreachable on purpose

TOKEN = "i" * 64
KEY = "ptr_portainer-admin-key-for-tests"
# Values that must never leave the facade, whatever field Portainer puts them in.
SECRETS = [
    "s3cr3t-db-password",
    "stack-env-token-value",
    "label-password-value",
    "traefik-rule-value",
    "/run/desktop/mnt/host/c/Users/nicol/OpenCode/Infra/certs",
    "/var/lib/docker/volumes/ea_data/_data",
    "deadbeefcafe0123456789",
    "uvicorn --secret-flag",
    "ghp_tokenInGitUrl",
    KEY,
]
NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)

ENDPOINTS = [
    {"Id": 7, "Name": "Mac-mini", "Type": 2, "Status": 1, "URL": "tcp://192.168.2.68:9001"},
    {"Id": 9, "Name": "Broken", "Type": 2, "Status": 2},
    {"Id": 5, "Name": "k8s", "Type": 5, "Status": 1},
]
STACKS = [
    {
        "Id": 1, "Name": "ea", "EndpointId": 7, "Status": 1,
        "Env": [{"name": "EA_POSTGRES_PASSWORD", "value": "s3cr3t-db-password"},
                {"name": "TOKEN", "value": "stack-env-token-value"}],
        "GitConfig": {"URL": "https://x-access-token:ghp_tokenInGitUrl@github.com/nicolaslallier/EA.git",
                      "ReferenceName": "refs/heads/main"},
        "ProjectPath": "/data/compose/1",
    },
    {"Id": 2, "Name": "old", "EndpointId": 7, "Status": 2, "Env": []},
    {"Id": 3, "Name": "elsewhere", "EndpointId": 9, "Status": 1},
]


EA_IMAGE = "ghcr.io/nicolaslallier/ea-backend:sha-abc1234@sha256:" + "a" * 64


def container(name, project=None, service=None, state="running", image=EA_IMAGE, **extra):
    labels = {
        "PASSWORD": "label-password-value",
        "traefik.http.routers.x.rule": "traefik-rule-value",
        "org.opencontainers.image.source": "https://github.com/nicolaslallier/EA",
    }
    if project:
        labels["com.docker.compose.project"] = project
        labels["com.docker.compose.service"] = service
    c = {
        "Id": "deadbeefcafe0123456789" + name,
        "Names": ["/" + name],
        "Image": image,
        "ImageID": "sha256:" + "b" * 64,
        "Command": "uvicorn --secret-flag",
        "State": state,
        "Status": "Up 2 hours",
        "Labels": labels,
        "Ports": [
            {"IP": "0.0.0.0", "PrivatePort": 8000, "PublicPort": 8301, "Type": "tcp"},
            {"IP": "::", "PrivatePort": 8000, "PublicPort": 8301, "Type": "tcp"},
            {"PrivatePort": 9000, "Type": "tcp"},
        ],
        "Mounts": [
            {"Type": "bind", "Source": "/run/desktop/mnt/host/c/Users/nicol/OpenCode/Infra/certs",
             "Destination": "/certs"},
            {"Type": "volume", "Name": "ea_data", "Source": "/var/lib/docker/volumes/ea_data/_data",
             "Destination": "/data"},
        ],
        "NetworkSettings": {"Networks": {"infra-net": {"IPAddress": "172.20.0.5"}, "ea_default": {}}},
        # Not in containers/json, but Portainer could add it: it must not pass through.
        "Config": {"Env": ["DB_PASSWORD=s3cr3t-db-password"]},
    }
    c.update(extra)
    return c


CONTAINERS = [
    container("ea-api-1", "ea", "api"),
    container("ea-api-2", "ea", "api", state="exited"),
    container("ea-web-1", "ea", "web", image="ghcr.io/nicolaslallier/ea-frontend:latest", Ports=[], Mounts=[]),
    container("lonely", image="redis:7", Ports=[], Mounts=[], NetworkSettings={"Networks": {"bridge": {}}}),
]
NETWORKS = [
    {"Name": "infra-net", "Id": "deadbeefcafe0123456789n", "Driver": "bridge",
     "IPAM": {"Config": [{"Subnet": "172.20.0.0/16", "Gateway": "172.20.0.1"}]},
     "Labels": {"PASSWORD": "label-password-value"}, "Options": {}},
    {"Name": "host", "Driver": "host", "IPAM": {"Config": None}},
]
VOLUMES = {
    "Volumes": [{"Name": "ea_data", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/ea_data/_data",
                 "Labels": {"PASSWORD": "label-password-value"}, "Options": None}],
    "Warnings": None,
}


def docker_data():
    return {7: {"containers": CONTAINERS, "networks": NETWORKS, "volumes": VOLUMES}, 9: None}


def built():
    return inventory.build(ENDPOINTS, STACKS, docker_data(), NOW)


# --- inventory.py: pure -------------------------------------------------------------------------

def test_no_secret_reaches_the_output():
    out = json.dumps(built())
    for s in SECRETS:
        assert s not in out, s


def test_shape_of_the_contract():
    inv = built()
    assert inv["version"] == 1 and inv["generated_at"] == "2026-12-01T09:00:00Z"
    assert [e["name"] for e in inv["environments"]] == ["Mac-mini", "Broken"]  # kubernetes left out
    env = inv["environments"][0]
    assert set(env) == {"id", "name", "status", "stacks", "services", "networks", "volumes"}
    assert env["id"] == 7 and env["status"] == "ok"
    assert env["stacks"] == [
        {"name": "ea", "status": "running", "git_url": "https://github.com/nicolaslallier/EA"},
        {"name": "old", "status": "stopped", "git_url": None},
    ]
    assert env["networks"] == [
        {"name": "host", "driver": "host", "subnets": []},
        {"name": "infra-net", "driver": "bridge", "subnets": ["172.20.0.0/16"]},
    ]
    assert env["volumes"] == [{"name": "ea_data", "driver": "local"}]


def test_a_service_is_one_entry_for_its_containers():
    services = {(s["compose_project"], s["compose_service"]): s for s in built()["environments"][0]["services"]}
    api = services[("ea", "api")]
    assert set(api) == {"compose_project", "compose_service", "state", "image_repository", "image_tag",
                        "image_digest", "source_repository", "networks", "volumes", "ports"}
    assert api["state"] == "running"  # one of the two runs
    assert api["image_repository"] == "ghcr.io/nicolaslallier/ea-backend"
    assert api["image_tag"] == "sha-abc1234" and api["image_digest"] == "sha256:" + "a" * 64
    assert api["source_repository"] == "https://github.com/nicolaslallier/EA"
    assert api["networks"] == ["ea_default", "infra-net"] and api["volumes"] == ["ea_data"]
    assert api["ports"] == [{"host_port": 8301, "container_port": 8000, "protocol": "tcp"}]
    web = services[("ea", "web")]
    assert web["image_tag"] == "latest" and web["image_digest"] is None and web["ports"] == []


def test_a_container_without_compose_labels_is_project_dash():
    services = {(s["compose_project"], s["compose_service"]): s for s in built()["environments"][0]["services"]}
    lonely = services[("-", "lonely")]
    assert lonely["image_repository"] == "redis" and lonely["image_tag"] == "7"
    assert lonely["networks"] == ["bridge"]


def test_a_project_label_without_a_service_label_takes_the_container_name():
    half = container("ea-worker-1", "ea", "x")
    del half["Labels"]["com.docker.compose.service"]
    data = {7: {"containers": [container("ea-api-1", "ea", "api"), half], "networks": [], "volumes": {}}}
    services = inventory.build(ENDPOINTS[:1], [], data, NOW)["environments"][0]["services"]
    names = sorted((s["compose_project"], s["compose_service"]) for s in services)
    assert names == [("ea", "api"), ("ea", "ea-worker-1")], names


def test_an_unreachable_environment_has_empty_lists():
    broken = built()["environments"][1]
    assert broken == {"id": 9, "name": "Broken", "status": "unreachable",
                      "stacks": [], "services": [], "networks": [], "volumes": []}


def test_only_three_labels_are_ever_read():
    src = open(os.path.join(ROOT, "inventory", "inventory.py")).read()
    read = set(re.findall(r'"((?:com\.docker|org\.opencontainers)[^"]*)"', src))
    assert read == {"com.docker.compose.project", "com.docker.compose.service",
                    "org.opencontainers.image.source"}, read


def test_image_references():
    p = inventory.parse_image
    assert p("ghcr.io/o/r:t@sha256:" + "c" * 64) == ("ghcr.io/o/r", "t", "sha256:" + "c" * 64)
    assert p("localhost:5000/r") == ("localhost:5000/r", None, None)
    assert p("localhost:5000/r:1.2") == ("localhost:5000/r", "1.2", None)
    assert p("sha256:" + "d" * 64) == (None, None, None)


def test_urls_lose_their_credentials():
    assert inventory.clean_url("https://u:p@github.com/a/b.git?x=1#y") == "https://github.com/a/b"
    assert inventory.clean_url("file:///etc/passwd") is None
    assert inventory.clean_url("") is None and inventory.clean_url(None) is None


# --- server.py: against a stub Portainer ----------------------------------------------------------

class StubPortainer(ThreadingHTTPServer):
    """Answers the five reads; endpoint 9's Docker answers 502. Records every request."""

    def __init__(self, delay=0.0, garbled=()):
        self.requests, self.delay, self.garbled = [], delay, set(garbled)
        stub = self

        class H(BaseHTTPRequestHandler):
            def _any(h):  # noqa: N805
                stub.requests.append((h.command, h.path, h.headers.get("X-API-Key")))
                time.sleep(stub.delay)
                if h.path in stub.garbled:  # not HTTP: urllib raises http.client.BadStatusLine
                    h.wfile.write(b"garbage\r\n\r\n")
                    return
                routes = {
                    "/api/endpoints": ENDPOINTS, "/api/stacks": STACKS,
                    "/api/endpoints/7/docker/containers/json?all=1": CONTAINERS,
                    "/api/endpoints/7/docker/networks": NETWORKS,
                    "/api/endpoints/7/docker/volumes": VOLUMES,
                }
                code, body = (200, routes[h.path]) if h.path in routes else (502, {"message": "down"})
                data = json.dumps(body).encode()
                h.send_response(code)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(data)))
                h.end_headers()
                h.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _any

            def log_message(h, *a):  # noqa: N805
                pass

        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


def facade(portainer_url, clock=time.monotonic):
    client = server.Portainer(portainer_url, KEY, timeout=5)
    cache = server.Cache(lambda: server.collect(client), ttl=60, clock=clock)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(TOKEN, cache))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{httpd.server_address[1]}", httpd


def call(url, method="GET", token=TOKEN, scheme="Bearer"):
    req = urllib.request.Request(url, method=method)
    if token is not None:
        req.add_header("Authorization", f"{scheme} {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


def test_the_inventory_with_the_token():
    stub = StubPortainer()
    url, httpd = facade(stub.url)
    code, body, headers = call(url + "/v1/inventory")
    assert code == 200, body
    assert headers["Content-Type"].startswith("application/json")
    inv = json.loads(body)
    assert [e["status"] for e in inv["environments"]] == ["ok", "unreachable"]
    for s in SECRETS:
        assert s not in body, s
    assert all(m == "GET" and k == KEY for m, _, k in stub.requests), stub.requests
    httpd.shutdown(), stub.shutdown()


def test_401_without_or_with_a_wrong_token():
    stub = StubPortainer()
    url, httpd = facade(stub.url)
    for token, scheme in ((None, "Bearer"), ("wrong", "Bearer"), (TOKEN[:-1], "Bearer"), (TOKEN + "x", "Bearer"),
                          (TOKEN, "Basic"), ("", "Bearer")):
        code, body, headers = call(url + "/v1/inventory", token=token, scheme=scheme)
        assert code == 401, (token, scheme, code)
        assert headers.get("WWW-Authenticate") == "Bearer"
        assert "environments" not in body
    assert stub.requests == []  # a refused caller costs Portainer nothing
    httpd.shutdown(), stub.shutdown()


def test_405_for_any_other_method_and_404_elsewhere():
    stub = StubPortainer()
    url, httpd = facade(stub.url)
    for m in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
        code, _, headers = call(url + "/v1/inventory", method=m)
        assert code == 405, (m, code)
        assert headers.get("Allow") == "GET"
    for p in ("/", "/v1/inventory/", "/v1/inventoryx", "/v1", "/api/endpoints", "/v1/inventory/../x"):
        assert call(url + p)[0] == 404, p
    assert stub.requests == []
    httpd.shutdown(), stub.shutdown()


def test_an_environment_answering_garbage_is_unreachable_not_fatal():
    stub = StubPortainer(garbled={"/api/endpoints/7/docker/networks"})
    url, httpd = facade(stub.url)
    code, body, _ = call(url + "/v1/inventory")
    assert code == 200, (code, body)
    assert [e["status"] for e in json.loads(body)["environments"]] == ["unreachable", "unreachable"]
    httpd.shutdown(), stub.shutdown()


def test_502_json_on_any_unexpected_failure():
    def boom():
        raise RuntimeError("secret detail " + KEY)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler(TOKEN, server.Cache(boom, ttl=60)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    code, body, headers = call(f"http://127.0.0.1:{httpd.server_address[1]}/v1/inventory")
    assert code == 502 and json.loads(body) == {"error": "internal_error"}, (code, body)
    assert headers["Content-Type"].startswith("application/json") and KEY not in body
    httpd.shutdown()


def test_502_when_portainer_does_not_answer():
    stub = StubPortainer()
    dead = stub.url
    stub.shutdown()
    stub.server_close()
    url, httpd = facade(dead)
    code, body, _ = call(url + "/v1/inventory")
    assert code == 502 and "environments" not in body, (code, body)
    assert KEY not in body
    httpd.shutdown()


def test_the_cache_serves_60_seconds_and_refreshes_once_at_a_time():
    now = [1000.0]
    stub = StubPortainer(delay=0.2)
    url, httpd = facade(stub.url, clock=lambda: now[0])
    results = []
    threads = [threading.Thread(target=lambda: results.append(call(url + "/v1/inventory")[0])) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * 5
    endpoints_calls = lambda: sum(1 for _, p, _ in stub.requests if p == "/api/endpoints")  # noqa: E731
    assert endpoints_calls() == 1, stub.requests
    now[0] += 59
    call(url + "/v1/inventory")
    assert endpoints_calls() == 1
    now[0] += 2
    call(url + "/v1/inventory")
    assert endpoints_calls() == 2
    httpd.shutdown(), stub.shutdown()


def test_config_comes_from_a_file_and_is_refused_incomplete():
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "inv.env")
        with open(path, "w") as f:
            f.write(f"# comment\nHOMELAB_INVENTORY_TOKEN={TOKEN}\nPORTAINER_API_KEY={KEY}\n")
        cfg = server.load_config(path)
        assert cfg == {"token": TOKEN, "key": KEY, "base_url": "https://portainer:9443"}
        with open(path, "w") as f:
            f.write(f"HOMELAB_INVENTORY_TOKEN=short\nPORTAINER_API_KEY={KEY}\n")
        try:
            server.load_config(path)
            raise AssertionError("a short token was accepted")
        except server.ConfigError as e:
            assert "short" not in str(e) and KEY not in str(e)
        with open(path, "w") as f:
            f.write(f"HOMELAB_INVENTORY_TOKEN={TOKEN}\n")
        try:
            server.load_config(path)
            raise AssertionError("a missing key was accepted")
        except server.ConfigError as e:
            assert TOKEN not in str(e)


# --- source guards ------------------------------------------------------------------------------

def sources():
    for path in sorted(glob.glob(os.path.join(ROOT, "inventory", "*.py"))):
        yield path, ast.parse(open(path).read(), path)


def test_source_portainer_is_only_ever_read():
    requests = 0
    for path, tree in sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name == "Request":
                    requests += 1
                    kw = {k.arg: k.value for k in node.keywords}
                    assert isinstance(kw.get("method"), ast.Constant) and kw["method"].value == "GET", path
                    assert "data" not in kw and len(node.args) == 1, path
                if name == "urlopen":
                    assert len(node.args) == 1 and not {k.arg for k in node.keywords} & {"data"}, path
                assert name not in ("HTTPConnection", "HTTPSConnection", "socket", "create_connection",
                                    "build_opener", "install_opener", "Popen", "run", "system"), (path, name)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                assert not any(m.split(".")[0] in ("subprocess", "socket", "requests") for m in mods), (path, mods)
                if isinstance(node, ast.ImportFrom):
                    names = {a.name for a in node.names}
                    assert not names & {"build_opener", "install_opener", "HTTPConnection", "HTTPSConnection"}, path
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value.upper() not in ("POST", "PUT", "DELETE", "PATCH"), (path, node.value)
    assert requests == 1, requests  # one door to Portainer


def _rendered_strings(tree):
    """Every string literal, an f-string rendered with {} for its fields; its inner parts not listed apart."""
    inner = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            inner.update(id(v) for v in node.values)
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in inner:
            yield node.value


def test_source_names_exactly_the_five_portainer_paths():
    paths = {s for _, tree in sources() for s in _rendered_strings(tree) if s.startswith("/api")}
    assert paths == {
        "/api/endpoints", "/api/stacks",
        "/api/endpoints/{}/docker/containers/json?all=1",
        "/api/endpoints/{}/docker/networks",
        "/api/endpoints/{}/docker/volumes",
    }, paths


def test_source_never_inspects_one_container():
    for path, tree in sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not re.search(r"containers/(?!json\b)", node.value), (path, node.value)
                assert "/exec" not in node.value and "/archive" not in node.value, (path, node.value)


def test_source_compares_the_token_in_constant_time():
    src = open(os.path.join(ROOT, "inventory", "server.py")).read()
    assert "hmac.compare_digest(" in src
    assert not re.search(r"==\s*self\.token|token\s*==|==\s*token\b", src)


def test_source_is_stdlib_only():
    stdlib = set(sys.stdlib_module_names) | {"inventory"}
    for path, tree in sources():
        for node in ast.walk(tree):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) else [])
            for m in mods:
                assert m.split(".")[0] in stdlib, (path, m)


# --- deployment guards --------------------------------------------------------------------------

def test_compose_service_holds_the_key_in_a_read_only_file_only():
    compose = yaml.safe_load(open(os.path.join(ROOT, "docker-compose.portainer.yml")))
    svc = compose["services"]["homelab-inventory"]
    env = svc.get("environment") or {}
    assert not any(re.search(r"KEY|TOKEN|SECRET|PASSWORD", k) for k in env), env
    assert "env_file" not in svc
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert str(svc["user"]).split(":")[0] not in ("0", "root")
    assert "ports" not in svc and "privileged" not in svc
    (vol,) = svc["volumes"]
    assert vol["type"] == "bind" and vol["read_only"] is True
    assert vol["source"].endswith("/.portainer-inventory.env")
    assert vol["bind"]["create_host_path"] is False
    assert "docker.sock" not in json.dumps(svc)
    assert svc["image"] == "infra-homelab-inventory:1" and svc["pull_policy"] == "never"
    images = open(os.path.join(ROOT, "scripts", "portainer-images.sh")).read()
    assert 'build "infra-homelab-inventory:1" "https://github.com/nicolaslallier/Infra.git#main:inventory"' in images
    ignored = open(os.path.join(ROOT, ".gitignore")).read().split()
    assert ".portainer-inventory.env" in ignored and ".portainer-inventory.env.new" in ignored


def test_inventory_env_pins_its_helper_and_cleans_up():
    sh = open(os.path.join(ROOT, "scripts", "inventory-env.sh")).read()
    assert re.search(r'HELPER_IMAGE="alpine:3\.22@sha256:[0-9a-f]{64}"', sh)
    assert "trap " in sh


# A docker that runs `docker run ... -c <script>` locally, /repo pointing at the mounted dir, and
# answers bao (docker exec) with FAKE_SECRET_JSON. Enough to run inventory-env.sh end to end, so a
# quoting mistake in the inner script fails here and not on the deploy host.
FAKE_DOCKER = r"""#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  ps) echo fakeid ;;
  exec) cat >/dev/null; printf '%s' "$FAKE_SECRET_JSON" ;;
  run)
    shift; src=""; script=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -v) src="${2%%:/repo}"; shift 2 ;;
        -c) script="$2"; shift 2; break ;;
        *) shift ;;
      esac
    done
    [ -z "${FAKE_FAIL_CHMOD:-}" ] || script="chmod() { return 1; }
$script"
    exec sh -c "${script//\/repo/$src}" "$@" ;;
  *) echo "fake docker: unexpected $*" >&2; exit 99 ;;
esac
"""


def run_inventory_env(fail_chmod=False, secret=None):
    import shutil
    import stat
    import subprocess
    import tempfile

    tmp = tempfile.mkdtemp()
    for rel in ("scripts/inventory-env.sh", "scripts/lib/bao.sh", "docker-compose.portainer.yml"):
        os.makedirs(os.path.join(tmp, os.path.dirname(rel)), exist_ok=True)
        shutil.copy(os.path.join(ROOT, rel), os.path.join(tmp, rel))
    with open(os.path.join(tmp, ".openbao.env"), "w") as f:
        f.write("BAO_TOKEN=fake-root-token\n")
    os.makedirs(os.path.join(tmp, "bin"))
    docker = os.path.join(tmp, "bin", "docker")
    with open(docker, "w") as f:
        f.write(FAKE_DOCKER)
    os.chmod(docker, 0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("PORTAINER_INFRA_DIR", "DOCKER_HOST")}
    env["PATH"] = os.path.join(tmp, "bin") + os.pathsep + env["PATH"]
    env["FAKE_SECRET_JSON"] = json.dumps({"data": {"data": secret or {
        "PORTAINER_API_KEY": KEY, "HOMELAB_INVENTORY_TOKEN": TOKEN}}})
    if fail_chmod:
        env["FAKE_FAIL_CHMOD"] = "1"
    r = subprocess.run(["bash", os.path.join(tmp, "scripts", "inventory-env.sh")], env=env,
                       capture_output=True, text=True, timeout=60)
    out = os.path.join(tmp, ".portainer-inventory.env")
    content = open(out).read() if os.path.exists(out) else None
    mode = stat.S_IMODE(os.stat(out).st_mode) if content is not None else None
    left = sorted(os.listdir(tmp))
    shutil.rmtree(tmp)
    return r, content, mode, left


def test_inventory_env_runs_end_to_end():
    r, content, mode, left = run_inventory_env()
    assert r.returncode == 0, r.stderr
    assert content.splitlines()[1:] == [f"HOMELAB_INVENTORY_TOKEN={TOKEN}", f"PORTAINER_API_KEY={KEY}",
                                        "PORTAINER_BASE_URL=https://portainer:9443"], content
    assert mode == 0o444 and ".portainer-inventory.env.new" not in left
    assert TOKEN not in r.stdout + r.stderr and KEY not in r.stdout + r.stderr


def test_inventory_env_leaves_no_key_behind_when_the_write_fails():
    r, content, _, left = run_inventory_env(fail_chmod=True)
    assert r.returncode != 0 and content is None
    assert ".portainer-inventory.env.new" not in left, left


def test_inventory_env_refuses_a_short_token_without_echoing_it():
    r, content, _, _ = run_inventory_env(secret={"PORTAINER_API_KEY": KEY, "HOMELAB_INVENTORY_TOKEN": "short"})
    assert r.returncode != 0 and content is None and "short" not in r.stderr.replace("is under", "")
    assert KEY not in r.stderr


def test_inventory_up_needs_neither_env_nor_portainer_api():
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "PORTAINER_INFRA_DIR", "LAN_IP")}
    r = subprocess.run(["make", "-n", "-C", ROOT, "inventory-up"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "check-env" not in r.stdout and "portainer-net" not in r.stdout, r.stdout
    assert "up -d --no-deps --force-recreate homelab-inventory" in r.stdout
    assert re.search(r"LAN_IP=", r.stdout), r.stdout


def test_vhost_exposes_one_read_and_nothing_else():
    conf = open(os.path.join(ROOT, "nginx", "conf.d", "inventaire.conf")).read()
    code = "\n".join(line.split("#", 1)[0] for line in conf.splitlines())
    assert "server_name inventaire.infra.famillelallier.net;" in code
    locs = re.findall(r"location\s+([^{]+?)\s*\{", code)
    assert locs == ["= /v1/inventory", "/"], locs
    inv = re.search(r"location = /v1/inventory \{(.*?)\n    \}", code, re.S).group(1)
    for d in ("limit_except GET { deny all; }", "limit_req zone=inventaire", "proxy_pass $upstream;",
              "set $upstream http://homelab-inventory:8000;"):
        assert d in inv, d
    assert re.search(r"location / \{\s*return 404;\s*\}", code)
    assert "auth_request" not in code and "oauth2" not in code


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"  FAIL  {name}: {e!r}")
    sys.exit(1 if failed else 0)
