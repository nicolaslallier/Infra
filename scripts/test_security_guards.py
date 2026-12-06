"""Static guards for the security review fixes (compose exposure, ...). stdlib + pyyaml.

Run: uv run -q --no-project --with pyyaml python scripts/test_security_guards.py
Each `test_*` function is one guard; main runs every one found in globals().
"""
import glob
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def compose_services():
    """(file, service) -> definition over the root docker-compose*.yml."""
    out = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "docker-compose*.yml"))):
        doc = yaml.safe_load(open(path)) or {}
        for name, svc in (doc.get("services") or {}).items():
            out[(os.path.basename(path), name)] = svc or {}
    return out


# The only (file, service) pairs that may publish a host port at all.
MAY_PUBLISH = {
    ("docker-compose.yml", "nginx"): "the edge: every backend is reached through it",
    ("docker-compose.dns.yml", "dns"): "LAN resolver, owns port 53",
    ("docker-compose.portainer.yml", "portainer"): "UI/API must not depend on the stack it deploys",
    ("docker-compose.data.yml", "s3"): "LAN S3 clients and the dev proxy, on ${LAN_IP}:8333",
    ("docker-compose.dev.yml", "dev-gateway"): "dev-session SSH, runs on the Mac Studio",
    ("docker-compose.colima.yml", "node-exporter"): "remote Colima VMs, scraped over the LAN",
    ("docker-compose.colima.yml", "cadvisor"): "remote Colima VMs, scraped over the LAN",
}
# Entries that may be bare (no address). nginx: Moria's 7777 is public on purpose.
BARE_ALLOWED = {
    ("docker-compose.yml", "nginx"): {"80:80", "443:443", "7777:7777"},
    ("docker-compose.colima.yml", "node-exporter"): {"9110:9100"},
    ("docker-compose.colima.yml", "cadvisor"): {"9338:8080"},
}
BOUND_PREFIXES = ("127.0.0.1:", "${LAN_IP:?", "${DEV_SSH_IP:?", "${DNS_IP:-${LAN_IP:?")


def test_only_edge_services_publish_ports():
    bad = []
    for (fname, name), svc in compose_services().items():
        entries = [str(e) for e in svc.get("ports") or []]
        if not entries:
            continue
        if (fname, name) not in MAY_PUBLISH:
            bad.append(f"{name} ({fname}): publishes ports but is not on the allow-list: {entries}")
            continue
        for e in entries:
            if "0.0.0.0" in e:
                bad.append(f"{name} ({fname}): {e} binds 0.0.0.0")
            elif e.startswith(BOUND_PREFIXES):
                continue
            elif e.split("/")[0] in BARE_ALLOWED.get((fname, name), ()):
                continue
            else:
                bad.append(f"{name} ({fname}): {e} is not bound to 127.0.0.1 or a required ${{LAN_IP:?...}}")
    assert not bad, "host ports outside the single-ingress rule:\n  " + "\n  ".join(bad)


def test_proxy_snippet_overwrites_xff():
    t = open(os.path.join(ROOT, "nginx/snippets/proxy.conf")).read()
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in t, "proxy.conf must overwrite X-Forwarded-For with $remote_addr"


def test_no_vhost_appends_client_xff():
    bad = []
    files = glob.glob(os.path.join(ROOT, "nginx/conf.d/*.conf")) + glob.glob(os.path.join(ROOT, "nginx/snippets/*"))
    for path in sorted(files):
        for n, line in enumerate(open(path), 1):
            if "$proxy_add_x_forwarded_for" in line and not line.lstrip().startswith("#"):
                bad.append(f"{os.path.relpath(path, ROOT)}:{n}")
    assert not bad, "appends the client-sent X-Forwarded-For: " + ", ".join(bad)


def test_tls_ciphers_are_aead_pfs():
    t = open(os.path.join(ROOT, "nginx/snippets/ssl.conf")).read()
    assert re.search(r"^\s*ssl_protocols\s+TLSv1\.2 TLSv1\.3;", t, re.M), "ssl_protocols must be exactly TLSv1.2 TLSv1.3"
    m = re.search(r"^\s*ssl_ciphers\s+([^;]+);", t, re.M)
    assert m, "ssl.conf has no ssl_ciphers"
    value = m.group(1).strip()
    assert "HIGH" not in value and "CBC" not in value, f"weak cipher spec: {value}"
    for suite in value.split(":"):
        assert "ECDHE" in suite and ("GCM" in suite or "CHACHA20" in suite), f"not AEAD+PFS: {suite}"


def _active(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def _location_block(conf, header):
    text = _active(conf)
    i = text.index(header)
    j = text.index("{", i)
    depth = 0
    for k in range(j, len(text)):
        depth += {"{": 1, "}": -1}.get(text[k], 0)
        if depth == 0:
            return text[j:k + 1]
    raise AssertionError("unbalanced braces")


def test_jarvis_api_is_gated():
    conf = open(os.path.join(ROOT, "nginx/conf.d/jarvis.conf")).read()
    b = _location_block(conf, "location /api/")
    assert re.search(r"^\s*auth_request\s+/oauth2/auth;", b, re.M), "/api/ has no auth_request"
    assert "error_page 401" not in b, "/api/ must answer 401, not redirect"
    inc = b.index("snippets/proxy.conf")
    for h in ("X-User $auth_user", "X-Email $auth_email"):
        m = re.search(r"proxy_set_header\s+" + re.escape(h) + ";", b)
        assert m and m.start() > inc, f"{h} missing or before the proxy.conf include"
    assert "auth_request_set $auth_user" in b and "auth_request_set $auth_email" in b


def test_jarvis_redirect_whitelist():
    env = compose_services()[("docker-compose.auth.yml", "oauth2-proxy")]["environment"]
    v = env["OAUTH2_PROXY_WHITELIST_DOMAINS"]
    assert not v.startswith("."), f"wildcard whitelist: {v}"
    assert set(v.split(",")) == {"jarvis.famillelallier.net", "jarvis.infra.famillelallier.net"}, v


def test_jarvis_alias_only_redirects():
    conf = open(os.path.join(ROOT, "nginx/conf.d/jarvis.conf")).read()
    parts = re.split(r"(?m)^server\s*\{", conf)[1:]
    assert len(parts) == 2, len(parts)
    alias = [x for x in parts if "server_name jarvis.infra.famillelallier.net;" in x]
    main = [x for x in parts if "server_name jarvis.famillelallier.net;" in x]
    assert len(alias) == 1 and len(main) == 1
    assert "proxy_pass" not in alias[0] and "auth_request" not in alias[0]
    assert "return 301 https://jarvis.famillelallier.net$request_uri;" in alias[0]
    assert "jarvis.infra" not in main[0].split("location")[0]


def _server_blocks(conf):
    text = _active(conf)
    for m in re.finditer(r"^server\s*\{", text, re.M):
        j = m.end() - 1
        depth = 0
        for k in range(j, len(text)):
            depth += {"{": 1, "}": -1}.get(text[k], 0)
            if depth == 0:
                yield text[j:k + 1]
                break


def test_llm_listener_is_dedicated():
    owners = []
    for f in sorted(glob.glob(os.path.join(ROOT, "nginx/conf.d/*.conf"))):
        for body in _server_blocks(open(f).read()):
            if re.search(r"^\s*listen\s+(?:[\w.\[\]:]*:)?4443\b", body, re.M):
                sn = re.search(r"^\s*server_name\s+([^;]+);", body, re.M)
                owners.append((os.path.basename(f), sn.group(1).strip() if sn else None))
    assert owners == [("litellm.conf", "litellm.infra.famillelallier.net")], owners
    ports = compose_services()[("docker-compose.yml", "nginx")]["ports"]
    assert "${LAN_IP:?Set LAN_IP in .env}:4443:4443" in ports, ports


def test_squid_llm_rule():
    conf = open(os.path.join(ROOT, "dev/egress/squid.conf")).read()
    acls = {}
    for m in re.finditer(r"^acl\s+(\S+)\s+port\s+(.+)$", conf, re.M):
        acls[m.group(1)] = m.group(2).split()
    rules = [l.split() for l in conf.splitlines() if l.startswith("http_access allow ") and "llm" in l.split()]
    assert rules, "no llm allow rule"
    for r in rules:
        ports = [a for a in r if a in acls]
        assert ports and all(acls[a] == ["4443"] for a in ports), r
        assert "tls_port" not in r, r
    allowed = [l for l in conf.splitlines() if l.startswith("acl allowed ")]
    assert allowed and all("litellm.infra.famillelallier.net" not in l for l in allowed), allowed


def test_realms_have_brute_force_protection():
    import glob, json
    files = sorted(glob.glob(os.path.join(ROOT, "keycloak/realm-import/*.json")))
    assert len(files) >= 4, files
    for f in files:
        r = json.load(open(f))
        assert r.get("bruteForceProtected") is True, f
        assert 5 <= r.get("failureFactor", 0) <= 10, f


def test_no_app_policy_reads_infra_env():
    import fnmatch
    files = sorted(glob.glob(os.path.join(ROOT, "openbao/policies/*.hcl")))
    assert len(files) >= 4, files
    target = "infra/data/env"
    for f in files:
        for m in re.finditer(r'path\s+"([^"]+)"', open(f).read()):
            p = m.group(1)
            # OpenBao: a trailing * is a prefix match, + matches one segment; be strict and
            # treat + as matching anything, so infra/+ is refused too.
            if p.endswith("*"):
                hit = target.startswith(p[:-1])
            else:
                hit = fnmatch.fnmatchcase(target, p.replace("+", "*"))
            assert not hit, f"{os.path.basename(f)}: path {p!r} covers {target}"


def test_actions_pinned_by_sha():
    pat = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}\s+#\s*v\d")
    n = 0
    for f in sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.y*ml"))):
        for i, line in enumerate(open(f), 1):
            m = re.match(r"\s*-?\s*uses:\s*(\S.*)$", line)
            if m and not m.group(1).startswith("./"):
                n += 1
                assert pat.match(m.group(1)), f"{os.path.basename(f)}:{i}: not pinned by SHA with a # vX comment: {m.group(1)}"
    assert n, "no uses: found"


def test_local_artifacts_ignored():
    lines = {l.strip() for l in open(os.path.join(ROOT, ".gitignore"))}
    for want in ("graphify-out/", "pf_*.txt"):
        assert want in lines, f".gitignore lacks {want}"


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = []
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            failed.append(name)
            print(f"FAIL {name}: {e}")
    if failed:
        print(f"{len(failed)} failed: {', '.join(failed)}")
        sys.exit(1)
    print(f"ok: {len(tests)} guards")


if __name__ == "__main__":
    main()
