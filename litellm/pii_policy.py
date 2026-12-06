"""Who is masked, and how, when a request leaves for a model (pure, no LiteLLM import).

The rule is inverted on purpose: everything is masked except the aliases in
`local_models`. An alias added in the admin UI under a free name is therefore
masked, never sent in clear. See docs/superpowers/specs/2026-11-14-litellm-cloud-pii-design.md.
"""
from dataclasses import dataclass

import yaml

LOCAL_PREFIXES = ("ollama/", "ollama_chat/")  # the inverted rule again: only Ollama counts as local
# ...and the exo cluster on the Macs, which speaks OpenAI's dialect. `openai/` alone would also be
# api.openai.com, so it counts as local only with an api_base written literally in config.yaml and
# equal to one of these (never os.environ/..., which this check cannot see).
LOCAL_OPENAI_BASES = ("http://192.168.1.142:52415/v1",)


def _is_local(params: dict) -> bool:
    model = str(params.get("model", ""))
    if model.startswith(LOCAL_PREFIXES):
        return True
    return model.startswith("openai/") and params.get("api_base") in LOCAL_OPENAI_BASES


def deployments_all_local(model: str, deployments: list[dict] | None) -> bool:
    """True when the router has deployments for `model` and every one is local (`_is_local`).
    An alias listed in local_models is only local if no deployment behind it (a UI-added one
    included) reaches a cloud provider; none at all is not proof of anything."""
    if not deployments:
        return False
    return all(isinstance(d, dict) and isinstance(d.get("litellm_params"), dict) and _is_local(d["litellm_params"])
               for d in deployments)


@dataclass(frozen=True)
class Decision:
    mask: bool
    groups: tuple[str, ...]


def load_policy(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def decide(policy: dict, model: str | None, team: str | None) -> Decision:
    if model is not None and model in policy["local_models"]:
        return Decision(False, ())
    if team is None:  # a key without a team, the master key: we do not know what to relax
        return Decision(True, tuple(policy["groups"]))
    return Decision(True, tuple(policy["teams"].get(team, policy["default"])))


def entities_for(policy: dict, groups: tuple[str, ...]) -> list[str]:
    return [e for g in groups for e in policy["groups"][g]["entities"]]


def validate(policy: dict, teams: dict, config: dict) -> list[str]:
    """Every inconsistency with teams.yaml and config.yaml; empty when safe."""
    errs: list[str] = []
    groups = set(policy.get("groups") or {})
    in_policy = set(policy.get("teams") or {})
    in_teams = set(teams.get("teams") or {})
    for t in sorted(in_policy - in_teams):
        errs.append(f"policy team '{t}' is not in teams.yaml")
    for t in sorted(in_teams - in_policy):
        errs.append(f"team '{t}' of teams.yaml has no entry in the policy (it would fall to default)")
    for where, gs in [(f"team '{t}'", g) for t, g in (policy.get("teams") or {}).items()] + [
        ("default", policy.get("default") or [])
    ]:
        for g in gs:
            if g not in groups:
                errs.append(f"{where}: unknown group '{g}'")

    by_name: dict[str, list[dict]] = {}
    for m in config.get("model_list", []):
        by_name.setdefault(m["model_name"], []).append(m.get("litellm_params") or {})
    for name in policy.get("local_models") or []:
        if name not in by_name:
            errs.append(f"local model '{name}' is not in config.yaml model_list")
        elif not all(_is_local(p) for p in by_name[name]):
            errs.append(
                f"local model '{name}' is not served by Ollama (ollama/, ollama_chat/) or exo (openai/ at "
                f"{', '.join(LOCAL_OPENAI_BASES)}); it must not be in local_models"
            )
    return errs


def chunk_text(text: str, max_chars: int = 100_000, overlap: int = 200) -> list[tuple[int, int]]:
    """(start, end) spans covering `text`, cut at line ends when possible.

    Each span after the first starts `overlap` characters before the previous end,
    so an email or a SIN cut by a hard boundary still lies whole inside one span.
    """
    if overlap >= max_chars:
        raise ValueError("overlap must be smaller than max_chars")
    n = len(text)
    spans: list[tuple[int, int]] = []
    start = 0
    while n:
        end = min(start + max_chars, n)
        if end < n:
            cut = text.rfind("\n", start + overlap + 1, end)  # past the overlap, so we always advance
            if cut != -1:
                end = cut + 1
        spans.append((start, end))
        if end >= n:
            return spans
        start = end - overlap
    return spans
