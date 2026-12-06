"""Static guards for the security review fixes (compose exposure, ...). stdlib + pyyaml.

Run: uv run -q --no-project --with pyyaml python scripts/test_security_guards.py
Each `test_*` function is one guard; main runs every one found in globals().
"""
import glob
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def compose_services():
    """service name -> (file, definition) over the root docker-compose*.yml."""
    out = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "docker-compose*.yml"))):
        doc = yaml.safe_load(open(path)) or {}
        for name, svc in (doc.get("services") or {}).items():
            out[name] = (os.path.basename(path), svc or {})
    return out


# An entry is safe when bound to a specific address.
BOUND_PREFIXES = ("127.0.0.1:", "${LAN_IP", "${DNS_IP", "${DEV_SSH_IP")
# (service, entry) allowed bare. nginx is the edge (Moria's 7777 is public on purpose).
BARE_ALLOWED = {
    ("nginx", "80:80"), ("nginx", "443:443"), ("nginx", "7777:7777"),
    # Remote Colima VMs (Mac Studio/mini/MacBook), scraped over the LAN by the laptop's Prometheus.
    ("node-exporter", "9110:9100"), ("cadvisor", "9338:8080"),
}


def test_only_edge_services_publish_ports():
    bad = []
    for name, (fname, svc) in compose_services().items():
        for entry in svc.get("ports") or []:
            e = str(entry)
            if e.startswith(BOUND_PREFIXES) or (name, e.split("/")[0]) in BARE_ALLOWED:
                continue
            bad.append(f"{name} ({fname}): {e}")
    assert not bad, "ports published on 0.0.0.0 (bind to 127.0.0.1 or ${LAN_IP}, or go through nginx):\n  " + "\n  ".join(bad)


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
