"""homelab-inventory: Portainer's view of the homelab, read-only and sanitised, behind a bearer token.

One route, `GET /v1/inventory` (plus `/health` for the container's healthcheck, which NGINX does not
expose). 401 without the token or with a wrong one, 405 for any other method, 404 anywhere else,
502 when Portainer does not answer at all. Answers are cached 60 s and a single refresh runs at a
time, so the facade cannot be used to hammer Portainer.

Configuration comes from ONE file, mounted read-only (default /run/secrets/homelab-inventory.env,
rendered by `make inventory-env` from OpenBao `infra/homelab-inventory`), never from the
environment: HOMELAB_INVENTORY_TOKEN (the bearer callers present), PORTAINER_API_KEY (the token of
the dedicated Portainer user `inventaire`) and optionally PORTAINER_BASE_URL.

Portainer CE has no read-only role, so that key is an administrator's: what bounds it is this code,
which only ever GETs five paths (scripts/test_homelab_inventory.py guards the source) and never
inspects one container, whose answer carries its Env. Stdlib only.
"""
import hmac
import http.client
import json
import logging
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import inventory

CONFIG_PATH = "/run/secrets/homelab-inventory.env"
DEFAULT_BASE_URL = "https://portainer:9443"
MIN_TOKEN_LENGTH = 32
TTL_SECONDS = 60
MAX_BODY = 32 * 1024 * 1024
ROUTE = "/v1/inventory"

log = logging.getLogger("homelab-inventory")


class ConfigError(Exception):
    pass


class PortainerError(Exception):
    pass


def load_config(path):
    """The three settings from a KEY=VALUE file. Errors name keys, never values."""
    values = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                values[k.strip()] = v.strip().strip('"').strip("'")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from None
    token = values.get("HOMELAB_INVENTORY_TOKEN", "")
    key = values.get("PORTAINER_API_KEY", "")
    if not key:
        raise ConfigError("PORTAINER_API_KEY is missing or empty")
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"HOMELAB_INVENTORY_TOKEN is missing or under {MIN_TOKEN_LENGTH} characters")
    return {"token": token, "key": key, "base_url": values.get("PORTAINER_BASE_URL") or DEFAULT_BASE_URL}


class Portainer:
    """Portainer's API, read-only: `get` is the one door, and it only ever sends a GET."""

    def __init__(self, base_url, key, timeout=10):
        self.base_url, self._key, self.timeout = base_url.rstrip("/"), key, timeout
        # Portainer serves 9443 with its own self-signed certificate, on infra-net: the same
        # trust portainer-stack.sh (curl -k) and portainer-metrics.py give it.
        self._tls = ssl.create_default_context()
        self._tls.check_hostname = False
        self._tls.verify_mode = ssl.CERT_NONE

    def get(self, path):
        req = urllib.request.Request(self.base_url + path, method="GET")
        req.add_header("X-API-Key", self._key)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._tls) as resp:
                body = resp.read(MAX_BODY + 1)
        except urllib.error.HTTPError as exc:
            raise PortainerError(f"{path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise PortainerError(f"{path}: {type(exc).__name__}") from None
        if len(body) > MAX_BODY:
            raise PortainerError(f"{path}: answer over {MAX_BODY} bytes")
        try:
            return json.loads(body)
        except ValueError:
            raise PortainerError(f"{path}: not JSON") from None


def collect(portainer, now=None):
    """Read Portainer and build the inventory. Raises PortainerError only when Portainer itself
    does not answer; an environment whose Docker does not is reported `unreachable`."""
    endpoints = portainer.get("/api/endpoints")
    stacks = portainer.get("/api/stacks")
    if not isinstance(endpoints, list) or not isinstance(stacks, list):
        raise PortainerError("unexpected answer shape")
    docker = {}
    for e in endpoints:
        if e.get("Type") not in inventory.DOCKER_TYPES:
            continue
        eid = int(e["Id"])  # an int, so it cannot change the path it is put in
        try:
            docker[eid] = {
                "containers": portainer.get(f"/api/endpoints/{eid}/docker/containers/json?all=1"),
                "networks": portainer.get(f"/api/endpoints/{eid}/docker/networks"),
                "volumes": portainer.get(f"/api/endpoints/{eid}/docker/volumes"),
            }
        except PortainerError as exc:
            log.warning("environment %s unreachable: %s", eid, exc)
            docker[eid] = None
    return inventory.build(endpoints, stacks, docker, now or datetime.now(timezone.utc))


class Cache:
    """The last answer (or failure) for `ttl` seconds; one refresh at a time, the others wait for it."""

    def __init__(self, fetch, ttl=TTL_SECONDS, clock=time.monotonic):
        self._fetch, self._ttl, self._clock = fetch, ttl, clock
        self._lock = threading.Lock()
        self._at, self._value, self._error = None, None, None

    def _fresh(self):
        return self._at is not None and self._clock() - self._at < self._ttl

    def get(self):
        with self._lock:
            if not self._fresh():
                try:
                    self._value, self._error = self._fetch(), None
                except PortainerError as exc:
                    # A failure is cached too: a down Portainer is asked once a minute, not per call.
                    self._value, self._error = None, exc
                self._at = self._clock()
            if self._error is not None:
                raise self._error
            return self._value


def handler(token, cache):
    expected = ("Bearer " + token).encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "homelab-inventory"
        sys_version = ""

        def _send(self, code, body, headers=()):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _path(self):
            return self.path.split("?", 1)[0]

        def do_GET(self):  # noqa: N802
            path = self._path()
            if path == "/health":
                return self._send(200, {"status": "ok"})
            if path != ROUTE:
                return self._send(404, {"error": "not_found"})
            given = self.headers.get("Authorization", "").encode()
            if not hmac.compare_digest(given, expected):
                return self._send(401, {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")])
            try:
                return self._send(200, cache.get())
            except PortainerError as exc:
                log.error("portainer unreachable: %s", exc)
                return self._send(502, {"error": "portainer_unreachable"})
            except Exception as exc:  # noqa: BLE001 -- a JSON 502, never a dropped connection or a traceback
                log.error("inventory failed: %s", type(exc).__name__)
                return self._send(502, {"error": "internal_error"})

        def _not_allowed(self):
            self._send(405, {"error": "method_not_allowed"}, [("Allow", "GET")])

        do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_TRACE = do_CONNECT = _not_allowed

        def log_message(self, fmt, *args):
            # The request line without its query string; headers (the token) are never logged,
            # nor the healthcheck's poll.
            path = getattr(self, "path", "-").split("?", 1)[0]
            if path == "/health":
                return
            log.info("%s %s %s", getattr(self, "command", "-"), path, args[1] if len(args) > 1 else "-")

    return Handler


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    path = argv[1] if len(argv) > 1 else CONFIG_PATH
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        log.error("refusing to start: %s", exc)
        return 1
    portainer = Portainer(cfg["base_url"], cfg["key"])
    cache = Cache(lambda: collect(portainer))
    httpd = ThreadingHTTPServer(("0.0.0.0", 8000), handler(cfg["token"], cache))  # nosec B104: infra-net only, no published port
    log.info("serving %s on :8000 from %s", ROUTE, cfg["base_url"])
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
