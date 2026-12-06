"""Plain-assert checks that pr_validation never runs a PR's own scripts with
the flow's privileges (it holds the Docker socket and the flow secrets).

Run from the repo root:
  uv run --no-project --python 3.12 --with prefect==3.8.7 --with fastapi \
    --with docker --with pyyaml python prefect/flows/test_pr_validation.py
"""

from __future__ import annotations

import base64
import io
import os
import tarfile
import subprocess
import tempfile

import pr_validation as pv


def _assert_sandboxed(kw, workspace):
    assert kw["network_mode"] == "none", kw
    assert not kw.get("environment"), "no env passthrough"
    assert "@sha256:" in kw["image"], "image must be pinned"
    assert kw["read_only"] is True
    assert kw["cap_drop"] == ["ALL"]
    assert "no-new-privileges" in " ".join(kw["security_opt"])
    assert kw["mem_limit"] and kw["pids_limit"] and kw["nano_cpus"]
    assert kw["timeout"] <= 300
    assert kw["tmpfs"], "writes go to a tmpfs"
    assert not any("docker.sock" in v for v in kw["volumes"]), kw["volumes"]
    assert kw["volumes"][workspace]["mode"] == "ro", "the clone is read-only"
    assert all(v["mode"] == "ro" for v in kw["volumes"].values()), "no writable host mount"


def test_sandbox_spec():
    kw = pv._sandbox_kwargs("/tmp/infra-ci/pr-1", ["true"])
    _assert_sandboxed(kw, "/tmp/infra-ci/pr-1")


def test_pr_scripts_only_run_in_sandbox():
    calls = []

    def boom(*a, **k):
        raise AssertionError(f"PR script ran in-process: {a}")

    def fake(**kw):
        calls.append(kw)
        if kw["image"] == pv.IMG_SANDBOX and "ci-fake-env" in " ".join(kw["command"]):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as t:
                data = b"A=1\n"
                info = tarfile.TarInfo(".env")
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
            return 0, "log\n%s\n%s\n%s\n" % (pv._TAR_BEGIN, base64.b64encode(buf.getvalue()).decode(), pv._TAR_END)
        return 0, "ok"

    real_run, real_docker = subprocess.run, pv._docker_run
    subprocess.run, pv._docker_run = boom, fake
    try:
        with tempfile.TemporaryDirectory() as ws:
            open(os.path.join(ws, ".env"), "w").close()
            results = pv._run_all(ws)
            assert os.path.isfile(os.path.join(ws, ".env"))
    finally:
        subprocess.run, pv._docker_run = real_run, real_docker

    sandboxed = [c for c in calls if c["image"] == pv.IMG_SANDBOX]
    text = [" ".join(c["command"]) for c in sandboxed]
    assert any("ci-fake-env.sh" in t for t in text)
    assert any("check-env.sh" in t for t in text)
    for c in sandboxed:
        ro = next(p for p, v in c["volumes"].items() if v["mode"] == "ro")
        _assert_sandboxed(c, ro)
    assert not any(c["image"] != pv.IMG_SANDBOX and "docker.sock" in str(c["volumes"]) for c in calls), "compose check needs no socket"
    assert [r["name"] for r in results][:2] == ["prepare workspace", "check-env"]


def test_adopt_generated_never_writes_through_a_symlink():
    # defence in depth: _run_all refuses symlinks first, but the adoption must hold alone
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(".env")
        info.size = 4
        t.addfile(info, io.BytesIO(b"A=1\n"))
    logs = "%s\n%s\n%s\n" % (pv._TAR_BEGIN, base64.b64encode(buf.getvalue()).decode(), pv._TAR_END)
    with tempfile.TemporaryDirectory() as ws:
        target = os.path.join(ws, "..", "victim")
        os.symlink(target, os.path.join(ws, ".env"))
        pv._adopt_generated(ws, logs)
        assert not os.path.lexists(target), "wrote through a PR symlink"
        assert os.path.isfile(os.path.join(ws, ".env")) and not os.path.islink(os.path.join(ws, ".env"))


def _patched_run_all(ws):
    calls = []
    real = pv._docker_run
    def fake(**kw):
        calls.append(kw)
        if "ci-fake-env" in " ".join(kw["command"]):
            return 0, "%s\n\n%s\n" % (pv._TAR_BEGIN, pv._TAR_END)
        return 0, "ok"

    pv._docker_run = fake
    real_adopt = pv._adopt_generated
    pv._adopt_generated = lambda ws, logs: ""
    try:
        results = pv._run_all(ws)
    finally:
        pv._docker_run = real
        pv._adopt_generated = real_adopt
    return calls, results


def test_symlink_anywhere_refuses_the_run():
    with tempfile.TemporaryDirectory() as ws:
        os.makedirs(os.path.join(ws, "nginx", "conf.d"))
        os.symlink("/etc/passwd", os.path.join(ws, "nginx", "conf.d", "x.conf"))
        assert pv._refuse_symlinks(ws) == "nginx/conf.d/x.conf"
        calls, results = _patched_run_all(ws)
        assert calls == [], "no container may start on a workspace holding a symlink"
        assert results[0]["name"] == "symlinks" and results[0]["code"] != 0
        assert "nginx/conf.d/x.conf" in results[0]["output"]


def test_symlinked_directory_is_refused():
    with tempfile.TemporaryDirectory() as ws:
        os.makedirs(os.path.join(ws, "nginx"))
        os.symlink("/", os.path.join(ws, "nginx", "snippets"))
        assert pv._refuse_symlinks(ws) == "nginx/snippets"


def test_clean_workspace_has_no_symlink():
    with tempfile.TemporaryDirectory() as ws:
        os.makedirs(os.path.join(ws, "nginx"))
        open(os.path.join(ws, "nginx", "a.conf"), "w").close()
        assert pv._refuse_symlinks(ws) is None


def test_check_containers_are_hardened():
    kw = pv._check_kwargs()
    assert kw["network_mode"] == "none" and kw["cap_drop"] == ["ALL"]
    assert kw["read_only"] is True and kw["user"] == "65534:65534"
    assert "no-new-privileges" in " ".join(kw["security_opt"])
    assert kw["mem_limit"] and kw["pids_limit"] and kw["tmpfs"]
    with tempfile.TemporaryDirectory() as ws:
        open(os.path.join(ws, ".env"), "w").close()
        calls, _ = _patched_run_all(ws)
    checked = [c for c in calls if c["image"] in (pv.IMG_NGINX, pv.IMG_PROMETHEUS)]
    assert len(checked) == 2
    for c in checked:
        assert c["network_mode"] == "none" and c["cap_drop"] == ["ALL"], c
        assert c["read_only"] is True and c["user"] == "65534:65534", c


def _run_clone(fake_out):
    calls = []

    def fake(**kw):
        calls.append(kw)
        return 0, fake_out

    pr = {"repo": "o/r", "number": 7, "head_ref": "main", "head_sha": "abc", "title": "t"}
    real = (pv._docker_run, pv._token, pv.flow_run)
    pv._docker_run, pv._token = fake, lambda: "TOKEN"
    pv.flow_run = type("F", (), {"id": "rid"})()
    ran = []
    real_all = pv._run_all
    pv._run_all = lambda ws: ran.append(ws) or [{"name": "x", "code": 0, "output": ""}]
    try:
        outcome = pv.run_checks.fn(pr)
    finally:
        pv._docker_run, pv._token, pv.flow_run = real
        pv._run_all = real_all
    return calls, outcome, ran


def test_clone_uses_pull_ref_and_checks_sha():
    calls, outcome, ran = _run_clone("some log\nabc\n")
    text = " ".join(" ".join(c["command"]) for c in calls)
    assert "refs/pull/7/head" in text and "--branch" not in text, text
    assert ran and outcome["results"][0]["name"] == "x"
    calls, outcome, ran = _run_clone("some log\ndeadbeef\n")
    assert not ran, "checks must not run on a head that is not the PR's"
    r = outcome["results"][0]
    assert r["name"] == "clone" and r["code"] != 0
    assert "TOKEN" not in r["output"]


def test_checks_can_read_a_0600_generated_file():
    seen = {}
    real, real_adopt = pv._docker_run, pv._adopt_generated

    def adopt(ws, logs):
        os.makedirs(os.path.join(ws, "certs"))
        key = os.path.join(ws, "certs", "infra.key")
        open(key, "w").close()
        os.chmod(key, 0o600)
        os.chmod(os.path.join(ws, "certs"), 0o700)
        return ""

    def fake(**kw):
        if kw["image"] == pv.IMG_NGINX:
            ws = next(iter(kw["volumes"])).rsplit("/nginx/", 1)[0]
            seen["mode"] = os.stat(os.path.join(ws, "certs", "infra.key")).st_mode & 0o044
            seen["dir"] = os.stat(os.path.join(ws, "certs")).st_mode & 0o005
        return 0, "ok"

    pv._docker_run, pv._adopt_generated = fake, adopt
    try:
        with tempfile.TemporaryDirectory() as ws:
            pv._run_all(ws)
    finally:
        pv._docker_run, pv._adopt_generated = real, real_adopt
    assert seen["mode"] == 0o044 and seen["dir"] == 0o005, seen


def test_symlink_planted_by_the_sandbox_output_is_refused():
    real, real_adopt = pv._docker_run, pv._adopt_generated
    calls = []

    def adopt(ws, logs):
        os.symlink("/etc/passwd", os.path.join(ws, "evil"))
        return ""

    pv._docker_run = lambda **kw: calls.append(kw) or (0, "ok")
    pv._adopt_generated = adopt
    try:
        with tempfile.TemporaryDirectory() as ws:
            results = pv._run_all(ws)
    finally:
        pv._docker_run, pv._adopt_generated = real, real_adopt
    assert [c["image"] for c in calls] == [pv.IMG_SANDBOX], "only the prepare step may run"
    assert results[0]["name"] == "symlinks" and "evil" in results[0]["output"]


if __name__ == "__main__":
    test_sandbox_spec()
    print("ok test_sandbox_spec")
    test_pr_scripts_only_run_in_sandbox()
    print("ok test_pr_scripts_only_run_in_sandbox")
    test_adopt_generated_never_writes_through_a_symlink()
    print("ok test_adopt_generated_never_writes_through_a_symlink")
    test_symlink_anywhere_refuses_the_run()
    print("ok test_symlink_anywhere_refuses_the_run")
    test_symlinked_directory_is_refused()
    print("ok test_symlinked_directory_is_refused")
    test_clean_workspace_has_no_symlink()
    print("ok test_clean_workspace_has_no_symlink")
    test_check_containers_are_hardened()
    print("ok test_check_containers_are_hardened")
    test_clone_uses_pull_ref_and_checks_sha()
    print("ok test_clone_uses_pull_ref_and_checks_sha")
    test_checks_can_read_a_0600_generated_file()
    print("ok test_checks_can_read_a_0600_generated_file")
    test_symlink_planted_by_the_sandbox_output_is_refused()
    print("ok test_symlink_planted_by_the_sandbox_output_is_refused")
