"""The homelab inventory, built from Portainer's answers: pure, no I/O.

What comes out is the contract EA's `decouvrir-homelab` flow reads (version 1). It is built field by
field from what Portainer returns, never by copying an object and deleting what is sensitive: a
field Portainer adds tomorrow (an `Env`, a label, a host path) is left behind by construction.

Never in the output: the `Env` of a stack or a container, a label other than the three read below,
a host path of a mount, a command, a container or network id, a credential in a git URL.
"""
from datetime import timezone
from urllib.parse import urlsplit, urlunsplit

VERSION = 1
# Portainer environment types served by its Docker API: local socket, agent, edge agent.
DOCKER_TYPES = {1, 2, 4}
# Portainer's StackStatus: 1 active, 2 inactive.
STACK_STATUS = {1: "running", 2: "stopped"}

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
SOURCE_LABEL = "org.opencontainers.image.source"


def clean_url(url):
    """An http(s) URL without its credentials, query, fragment or trailing `.git`; None otherwise.

    Without `.git`, a stack's git URL and an image's source label name a repository the same way."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    host += f":{port}" if port else ""
    path = parts.path[:-4] if parts.path.endswith(".git") else parts.path
    return urlunsplit((parts.scheme, host, path, "", ""))


def parse_image(ref):
    """(repository, tag, digest) of an image reference as Docker reports it; an image id gives Nones."""
    if not isinstance(ref, str) or not ref or ref.startswith("sha256:"):
        return None, None, None
    name, _, digest = ref.partition("@")
    tag = None
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        name, tag = name[:colon], name[colon + 1:]
    return name, tag or None, digest or None


def _container_name(c):
    names = c.get("Names") or []
    return str(names[0]).lstrip("/") if names else ""


def _ports(c):
    seen = set()
    for p in c.get("Ports") or []:
        if p.get("PublicPort"):
            seen.add((int(p["PublicPort"]), int(p.get("PrivatePort") or 0), str(p.get("Type") or "tcp")))
    return [{"host_port": h, "container_port": c_, "protocol": t} for h, c_, t in sorted(seen)]


def _services(containers):
    """One entry per compose service; its containers' networks, volumes and ports put together."""
    groups = {}
    for c in sorted(containers, key=_container_name):
        labels = c.get("Labels") or {}
        project = labels.get(PROJECT_LABEL)
        key = (project, labels.get(SERVICE_LABEL) or _container_name(c)) if project else ("-", _container_name(c))
        groups.setdefault(key, []).append(c)
    out = []
    for (project, service), members in sorted(groups.items()):
        running = [c for c in members if c.get("State") == "running"]
        lead = (running or members)[0]
        repo, tag, digest = parse_image(lead.get("Image"))
        networks, volumes, ports = set(), set(), {}
        for c in members:
            networks.update(((c.get("NetworkSettings") or {}).get("Networks") or {}).keys())
            volumes.update(m["Name"] for m in c.get("Mounts") or [] if m.get("Type") == "volume" and m.get("Name"))
            for p in _ports(c):
                ports[(p["host_port"], p["container_port"], p["protocol"])] = p
        out.append({
            "compose_project": project,
            "compose_service": service,
            "state": str(lead.get("State") or "unknown"),
            "image_repository": repo,
            "image_tag": tag,
            "image_digest": digest,
            "source_repository": clean_url((lead.get("Labels") or {}).get(SOURCE_LABEL)),
            "networks": sorted(networks),
            "volumes": sorted(volumes),
            "ports": [ports[k] for k in sorted(ports)],
        })
    return out


def _networks(networks):
    out = []
    for n in networks or []:
        subnets = [c["Subnet"] for c in (n.get("IPAM") or {}).get("Config") or [] if c.get("Subnet")]
        out.append({"name": str(n.get("Name")), "driver": str(n.get("Driver") or ""), "subnets": sorted(subnets)})
    return sorted(out, key=lambda n: n["name"])


def _volumes(volumes):
    listed = (volumes or {}).get("Volumes") or []
    return sorted(({"name": str(v.get("Name")), "driver": str(v.get("Driver") or "")} for v in listed),
                  key=lambda v: v["name"])


def _stacks(stacks, endpoint_id):
    out = []
    for s in stacks:
        if s.get("EndpointId") != endpoint_id:
            continue
        out.append({
            "name": str(s.get("Name")),
            "status": STACK_STATUS.get(s.get("Status"), "unknown"),
            "git_url": clean_url((s.get("GitConfig") or {}).get("URL")),
        })
    return sorted(out, key=lambda s: s["name"])


def build(endpoints, stacks, docker, now):
    """The inventory. `docker` maps an environment id to its {containers, networks, volumes}, or to
    None when that environment did not answer: it is then `unreachable`, every list empty."""
    environments = []
    for e in endpoints:
        if e.get("Type") not in DOCKER_TYPES:
            continue
        eid = int(e["Id"])
        data = docker.get(eid)
        env = {"id": eid, "name": str(e.get("Name")), "status": "unreachable",
               "stacks": [], "services": [], "networks": [], "volumes": []}
        if data is not None:
            env.update(status="ok", stacks=_stacks(stacks, eid), services=_services(data["containers"]),
                       networks=_networks(data["networks"]), volumes=_volumes(data["volumes"]))
        environments.append(env)
    return {
        "version": VERSION,
        "generated_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environments": environments,
    }
