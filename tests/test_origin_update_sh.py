from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPDATE_SH = ROOT / "deploy" / "origin" / "update.sh"


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_fake_origin(tmp_path: Path) -> dict[str, Path]:
    """Create a bare origin git repo, local clone at $ROOT/repo, and fake docker/curl."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    root = tmp_path / "mcp-origin"
    repo = root / "repo"
    bin_dir = tmp_path / "bin"
    state_file = tmp_path / "docker_state.json"
    calls_log = tmp_path / "calls.log"
    bin_dir.mkdir(parents=True)
    root.mkdir(parents=True)

    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "main"], check=True, capture_output=True)

    (work / "deploy" / "origin").mkdir(parents=True)
    (work / "deploy" / "usaspending").mkdir(parents=True)
    (work / "deploy" / "origin" / "gateway.conf.template").write_text("gateway v1\n", encoding="utf-8")
    (work / "deploy" / "origin" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (work / "deploy" / "usaspending" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (work / "deploy" / "services.json").write_text(json.dumps({"usaspending": {
        "endpoint": "https://usaspending.1102tools.com/mcp", "origin": "https://usaspending-origin.1102tools.com"}}),
        encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "tag", "usaspending/v1.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main", "--tags"], check=True, capture_output=True)

    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)

    state_file.write_text(json.dumps({"images": {}, "containers": {}, "fail_compose": False}), encoding="utf-8")

    # Fake docker CLI backed by docker_state.json
    _make_executable(
        bin_dir / "docker",
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
calls_path = Path({str(calls_log)!r})
args = sys.argv[1:]
with calls_path.open("a", encoding="utf-8") as f:
    f.write("docker " + " ".join(args) + "\\n")
state = json.loads(state_path.read_text(encoding="utf-8"))

if args[:2] == ["image", "inspect"]:
    ref = args[-1]
    label = state["images"].get(ref)
    if label is None:
        sys.exit(1)
    print(label)
    sys.exit(0)

if args[:1] == ["inspect"]:
    fmt = args[2]
    cid = args[-1]
    c = state["containers"].get(cid)
    if not c:
        sys.exit(1)
    if "State.Status" in fmt:
        print(c["status"])
    else:
        print(c["sha"])
    sys.exit(0)

if args[:1] == ["build"]:
    label = ""
    tags = []
    i = 1
    while i < len(args):
        if args[i] == "--label":
            label = args[i + 1].split("=", 1)[1]
            i += 2
        elif args[i] == "-t":
            tags.append(args[i + 1])
            i += 2
        else:
            i += 1
    for t in tags:
        state["images"][t] = label
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:1] == ["tag"]:
    src, dst = args[1], args[2]
    state["images"][dst] = state["images"][src]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:1] == ["compose"]:
    if "ps" in args and "-q" in args:
        slug = args[-1]
        if slug in state["containers"]:
            print(slug)
        sys.exit(0)
    if "up" in args:
        if state.get("fail_compose"):
            sys.exit(1)
        for ref, sha in list(state["images"].items()):
            if ref.endswith(":live"):
                slug = ref.split("/", 1)[1].split(":", 1)[0]
                state["containers"][slug] = {{"sha": sha, "status": "running"}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(0)

if args[:2] == ["image", "ls"]:
    repo = args[-1]
    for ref in state["images"]:
        if ref.startswith(repo + ":"):
            print(ref.split(":", 1)[1])
    sys.exit(0)

if args[:2] == ["image", "rm"] or args[:2] == ["image", "prune"]:
    sys.exit(0)
""",
    )

    # Fake curl: the Origin's /health (Host: <slug>-origin...) returns the running
    # container's sha; a Worker's public /health returns state["worker"][slug].
    _make_executable(
        bin_dir / "curl",
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as f:
    f.write("curl " + " ".join(sys.argv[1:]) + "\\n")
host = ""
for i, a in enumerate(sys.argv):
    if a == "-H" and i + 1 < len(sys.argv) and sys.argv[i + 1].startswith("Host:"):
        host = sys.argv[i + 1].split(":", 1)[1].strip()
if not host:
    url = next(a for a in sys.argv[1:] if a.startswith("https://"))
    slug = url.split("//", 1)[1].split(".", 1)[0]
    worker = state.get("worker", {{}}).get(slug)
    if worker is None:
        sys.exit(22)
    print(json.dumps({{"status": "ok", "release_sha": "x", "worker_release_sha": worker}}))
    sys.exit(0)
slug = host.split("-origin.", 1)[0]
c = state["containers"].get(slug)
if c and c["status"] == "running" and not state.get("origin_unhealthy"):
    print(json.dumps({{"status": "ok", "release_sha": c["sha"]}}))
""",
    )

    return {
        "origin": origin,
        "work": work,
        "root": root,
        "repo": repo,
        "bin_dir": bin_dir,
        "state_file": state_file,
        "calls_log": calls_log,
    }


def test_update_sh_syntax() -> None:
    res = subprocess.run(["bash", "-n", str(UPDATE_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_shr3_recovers_when_live_tag_matches_but_running_container_is_stale(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    sha = subprocess.check_output(
        ["git", "-C", str(env_paths["work"]), "rev-parse", "usaspending/v1.0.0^{commit}"],
        text=True,
    ).strip()

    # Simulate a prior mid-run failure: :live was already tagged with $sha,
    # but the running container is still on an old sha.
    state = json.loads(env_paths["state_file"].read_text(encoding="utf-8"))
    state["images"][f"mcp-origin/usaspending:{sha}"] = sha
    state["images"]["mcp-origin/usaspending:live"] = sha
    state["containers"]["usaspending"] = {"sha": "old-sha", "status": "running"}
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{env_paths['bin_dir']}:{env['PATH']}"
    env["MCP_ORIGIN_ROOT"] = str(env_paths["root"])
    env["MCP_ORIGIN_SIGNERS"] = "none"

    res = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert f"usaspending: live on {sha}" in res.stdout

    after = json.loads(env_paths["state_file"].read_text(encoding="utf-8"))
    assert after["containers"]["usaspending"]["sha"] == sha


def test_shr3_retries_gateway_recreate_after_mid_run_compose_failure(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    sha = subprocess.check_output(
        ["git", "-C", str(env_paths["work"]), "rev-parse", "usaspending/v1.0.0^{commit}"],
        text=True,
    ).strip()

    # Start with usaspending already running on sha, but fail docker compose on run 1.
    state = json.loads(env_paths["state_file"].read_text(encoding="utf-8"))
    state["images"][f"mcp-origin/usaspending:{sha}"] = sha
    state["images"]["mcp-origin/usaspending:live"] = sha
    state["containers"]["usaspending"] = {"sha": sha, "status": "running"}
    state["fail_compose"] = True
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{env_paths['bin_dir']}:{env['PATH']}"
    env["MCP_ORIGIN_ROOT"] = str(env_paths["root"])
    env["MCP_ORIGIN_SIGNERS"] = "none"

    # Run 1 syncs gateway.conf.template to disk, then fails during docker compose up.
    r1 = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    assert r1.returncode != 0
    assert (env_paths["root"] / "gateway.conf.template").exists()
    assert not (env_paths["root"] / ".applied-config" / "gateway.conf.template.sha256").exists()

    # Run 2 (no new git commits: new_main == prev_main) must still recreate gateway and stamp it.
    state["fail_compose"] = False
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")
    env_paths["calls_log"].write_text("", encoding="utf-8")

    r2 = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    calls_r2 = env_paths["calls_log"].read_text(encoding="utf-8")
    assert "--force-recreate --no-deps gateway" in calls_r2
    assert (env_paths["root"] / ".applied-config" / "gateway.conf.template.sha256").exists()

    # Run 3 with everything applied must be a clean no-op (no compose up).
    env_paths["calls_log"].write_text("", encoding="utf-8")
    r3 = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr
    calls_r3 = env_paths["calls_log"].read_text(encoding="utf-8")
    assert "up -d" not in calls_r3


COPY_SRC_SH = ROOT / "deploy" / "origin" / "copy-src.sh"


def _stage(repo: Path, src: Path) -> subprocess.CompletedProcess:
    script = f'. {COPY_SRC_SH}; stage_copy_src "$1" "$2" scripts/load_x.py servers/x-mcp'
    return subprocess.run(["bash", "-c", script, "-", str(repo), str(src)], capture_output=True, text=True)


def _partial_clone(env_paths: dict[str, Path]) -> Path:
    """Replace $ROOT/repo with a blob-less partial clone, as on the origin server."""
    origin, work, repo = env_paths["origin"], env_paths["work"], env_paths["repo"]
    for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        subprocess.run(["git", "-C", str(origin), "config", key, "true"], check=True)
    (work / "scripts").mkdir(exist_ok=True)
    (work / "servers" / "x-mcp").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "load_x.py").write_text("print('v1')\n", encoding="utf-8")
    (work / "servers" / "x-mcp" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "loader"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    subprocess.run(["rm", "-rf", str(repo)], check=True)
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{origin}", str(repo)],
                   check=True, capture_output=True)
    return repo


def test_copy_syncs_never_fetch_and_update_sh_fetches_their_blobs(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    repo = _partial_clone(env_paths)
    src = tmp_path / "copy" / "src"
    src.parent.mkdir()

    # Blobs missing and nothing staged: the sync fails without writing to the checkout.
    res = _stage(repo, src)
    assert res.returncode != 0 and "run update.sh" in res.stderr
    assert not src.exists()

    env = os.environ.copy()
    env["PATH"] = f"{env_paths['bin_dir']}:{env['PATH']}"
    env["MCP_ORIGIN_ROOT"] = str(env_paths["root"])
    env["MCP_ORIGIN_SIGNERS"] = "none"
    res = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    assert "blobs for the copy syncs" in res.stdout, res.stderr

    res = _stage(repo, src)
    assert res.returncode == 0, res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v1')\n"

    # A new commit the sync sees before update.sh fetched its blobs: keep the staged code.
    work = env_paths["work"]
    (work / "scripts" / "load_x.py").write_text("print('v2')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-qam", "v2"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"], check=True)
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "refs/incoming/main"], check=True)
    res = _stage(repo, src)
    assert res.returncode == 0 and "staged last time" in res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v1')\n"

    subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    res = _stage(repo, src)
    assert res.returncode == 0 and not res.stderr, res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v2')\n"


def _env(env_paths: dict[str, Path]) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{env_paths['bin_dir']}:{env['PATH']}"
    env["MCP_ORIGIN_ROOT"] = str(env_paths["root"])
    env["MCP_ORIGIN_SIGNERS"] = "none"
    return env


def _push_update_sh(env_paths: dict[str, Path], content: str, msg: str) -> None:
    work = env_paths["work"]
    (work / "deploy" / "origin" / "update.sh").write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-qm", msg], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)


def _installed(env_paths: dict[str, Path]) -> Path:
    installed = env_paths["root"] / "update.sh"
    installed.write_text(UPDATE_SH.read_text(encoding="utf-8"), encoding="utf-8")
    installed.chmod(0o755)
    return installed


def test_release_stamp_written_for_healthy_server(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    sha = subprocess.check_output(
        ["git", "-C", str(env_paths["work"]), "rev-parse", "usaspending/v1.0.0^{commit}"], text=True).strip()
    res = subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert (env_paths["root"] / "release" / "usaspending").read_text().strip() == sha


def test_self_update_installs_main_version_after_a_good_trial_run(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    installed = _installed(env_paths)
    v2 = UPDATE_SH.read_text(encoding="utf-8") + "\n# v2\n"
    _push_update_sh(env_paths, v2, "update.sh v2")
    res = subprocess.run(["bash", str(installed), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "updated itself" in res.stdout
    assert installed.read_text(encoding="utf-8") == v2
    assert (env_paths["root"] / "update.sh.prev").read_text(encoding="utf-8") == UPDATE_SH.read_text(encoding="utf-8")
    # Next run: nothing to update.
    res = subprocess.run(["bash", str(installed), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    assert res.returncode == 0 and "trying" not in res.stdout, res.stderr


def test_self_update_keeps_current_version_when_trials_fail(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    installed = _installed(env_paths)
    original = installed.read_text(encoding="utf-8")
    _push_update_sh(env_paths, "#!/usr/bin/env bash\necho broken >&2\nexit 1\n", "broken update.sh")
    for i in range(3):
        res = subprocess.run(["bash", str(installed), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
        assert res.returncode == 1
        assert installed.read_text(encoding="utf-8") == original
        # The current version did the run's work after the failed trial, so the failure counts.
        assert f"counts against main's ({i + 1} of 3)" in res.stderr
        if i == 0:
            assert "usaspending: live on" in res.stdout
    assert (env_paths["root"] / ".applied-config" / "update.sh.rejected").exists()
    # Rejected: the current version does the work again, and says main's needs a look (exit 3).
    res = subprocess.run(["bash", str(installed), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    assert res.returncode == 3, res.stderr
    assert "trying" not in res.stdout
    assert "failed its trial runs" in (env_paths["root"] / ".applied-config" / "attention").read_text()


def test_self_update_does_not_blame_main_for_failures_the_current_version_has_too(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    installed = _installed(env_paths)
    original = installed.read_text(encoding="utf-8")
    _push_update_sh(env_paths, UPDATE_SH.read_text(encoding="utf-8") + "\n# v2\n", "update.sh v2")
    # Both versions fail the same way (here the server never gets healthy on its release).
    curl = env_paths["bin_dir"] / "curl"
    curl.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    env = {**_env(env_paths), "MCP_ORIGIN_HEALTH_TRIES": "1"}
    for _ in range(4):
        res = subprocess.run(["bash", str(installed), "usaspending"], env=env, capture_output=True, text=True,
                             timeout=600)
        assert res.returncode == 1
        assert "not counted against main's" in res.stderr
    assert not (env_paths["root"] / ".applied-config" / "update.sh.rejected").exists()
    assert installed.read_text(encoding="utf-8") == original


def test_self_update_rejects_a_version_that_does_not_parse(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    installed = _installed(env_paths)
    original = installed.read_text(encoding="utf-8")
    _push_update_sh(env_paths, "#!/usr/bin/env bash\nif then\n", "unparseable update.sh")
    res = subprocess.run(["bash", str(installed), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    assert res.returncode == 3, res.stderr
    assert "does not parse" in res.stderr
    assert installed.read_text(encoding="utf-8") == original


def test_copy_src_stages_the_release_commit_not_main(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    repo = _partial_clone(env_paths)
    root = env_paths["root"]
    subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    v1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "origin/main"], text=True).strip()
    work = env_paths["work"]
    (work / "scripts" / "load_x.py").write_text("print('v2')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-qam", "v2 (unreleased)"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=_env(env_paths), capture_output=True, text=True)
    (root / "release").mkdir(exist_ok=True)
    (root / "release" / "x").write_text(v1 + "\n")
    src = tmp_path / "copy" / "src"
    src.parent.mkdir()
    script = (f'. {COPY_SRC_SH}; COPY_SRC_REF=$(copy_src_ref "$1" x) '
              f'stage_copy_src "$1/repo" "$2" scripts/load_x.py servers/x-mcp')
    res = subprocess.run(["bash", "-c", script, "-", str(root), str(src)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v1')\n"
    assert (src / "SOURCE_COMMIT").read_text().strip() == v1
    # No stamp: main, as before.
    (root / "release" / "x").unlink()
    res = subprocess.run(["bash", "-c", script, "-", str(root), str(src)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v2')\n"


INSTALL_UNITS = ROOT / "deploy" / "origin" / "install-units.sh"


def _bash4() -> bool:
    out = subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout
    return int(out.strip() or 0) >= 4


def test_install_units_routes_journald_config_and_skips_sudo_when_nothing_changed(tmp_path: Path) -> None:
    import getpass
    import pytest
    if not _bash4():
        pytest.skip("install-units.sh needs bash 4 (mapfile)")
    src, dest, journald, bin_dir = (tmp_path / d for d in ("src", "system", "journald.conf.d", "bin"))
    for d in (src / "journald.conf.d", dest, bin_dir):
        d.mkdir(parents=True)
    (src / "demo.service").write_text("[Service]\nType=oneshot\nUser=origin\nExecStart=/bin/true\n")
    (src / "demo.timer").write_text("[Timer]\nOnCalendar=hourly\n[Install]\nWantedBy=timers.target\n")
    (src / "journald.conf.d" / "size.conf").write_text("[Journal]\nSystemMaxUse=2G\n")
    run_user = tmp_path / "run-user"
    run_user.write_text(getpass.getuser())
    calls = tmp_path / "calls.log"
    _make_executable(bin_dir / "sudo", f'#!/bin/sh\necho "sudo $*" >> {calls}\n[ "$1" = -n ] && shift\nexec "$@"\n')
    _make_executable(bin_dir / "systemctl", f'#!/bin/sh\necho "systemctl $*" >> {calls}\n'
                                            'case "$1" in is-active|is-enabled) exit 1 ;; esac\n')
    _make_executable(bin_dir / "systemd-analyze", "#!/bin/sh\nexit 0\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "SYSTEMD_UNIT_DIR": str(dest),
           "JOURNALD_CONF_DIR": str(journald), "MCP_ORIGIN_RUN_USER_FILE": str(run_user)}
    if os.geteuid() == 0:
        pytest.skip("runs as a non-root user so the sudo path is exercised")

    out = subprocess.run(["bash", str(INSTALL_UNITS), str(src)], env=env, capture_output=True, text=True, check=True)
    assert (journald / "size.conf").read_text() == "[Journal]\nSystemMaxUse=2G\n"
    assert not (dest / "journald.conf.d").exists()
    assert f"User={getpass.getuser()}" in (dest / "demo.service").read_text()
    log = calls.read_text()
    assert "systemctl restart systemd-journald" in log and "systemctl enable --now demo.timer" in log
    assert "restarted systemd-journald" in out.stdout

    calls.write_text("")
    subprocess.run(["bash", str(INSTALL_UNITS), str(src)], env=env, capture_output=True, text=True, check=True)
    assert calls.read_text() == ""  # nothing changed: no sudo, so no journal lines every minute


def test_update_sh_keeps_the_attachments_job_script_in_sync() -> None:
    text = UPDATE_SH.read_text()
    assert '"deploy/origin/sam-attachments/sync.py:sam-attachments-sync.py"' in text
    unit = (ROOT / "deploy" / "origin" / "sam-attachments-sync.service").read_text()
    assert "/opt/mcp-origin/sync/sam-attachments-sync.py" in unit
    assert "User=origin" in unit and "OnFailure=origin-copy-check.service" in unit
    timer = (ROOT / "deploy" / "origin" / "sam-attachments-sync.timer").read_text()
    assert "OnCalendar=*-*-* 00/4:00:00 UTC" in timer and "Persistent=true" in timer


# --- The Origin follows the Worker ------------------------------------------------


def test_update_sh_clears_old_sam_entities_images_and_keeps_one_spare() -> None:
    """Every sam-entities change built a new image and none was ever removed. Now the one it ran is kept as
    :prev and older ones go, but only after the new one has started."""
    source = (ROOT / "deploy/origin/update.sh").read_text(encoding="utf-8")
    block = source[source.index("build_tree_image sam-entities\n"):source.index("# The copies run only with the compose")]
    tag_prev = block.index('docker tag "mcp-origin/sam-entities:live" "mcp-origin/sam-entities:prev"')
    tag_live = block.index('docker tag "mcp-origin/sam-entities:$se_tree" "mcp-origin/sam-entities:live"')
    started = block.index("up -d --no-deps sam-entities; then")
    removed = block.index("xargs docker image rm -f")
    assert tag_prev < tag_live < started < removed
    assert 'grep -vxE "live|prev|$se_tree"' in block
    assert 'needs_look "sam-entities: could not start $se_tree"' in block


def _state(env_paths: dict[str, Path]) -> dict:
    return json.loads(env_paths["state_file"].read_text(encoding="utf-8"))


def _set_state(env_paths: dict[str, Path], **changes) -> None:
    state = _state(env_paths)
    state.update(changes)
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")


def _release(env_paths: dict[str, Path], tag: str) -> str:
    work = env_paths["work"]
    (work / "deploy" / "usaspending" / "Dockerfile").write_text(f"FROM scratch\n# {tag}\n", encoding="utf-8")
    # Later than the first release's commit (tags sort by date, as in production).
    later = {**os.environ, "GIT_COMMITTER_DATE": "2030-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2030-01-01T00:00:00Z"}
    subprocess.run(["git", "-C", str(work), "commit", "-qam", tag], check=True, env=later)
    subprocess.run(["git", "-C", str(work), "tag", tag], check=True, env=later)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main", tag], check=True)
    return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()


def _run(env_paths: dict[str, Path], **extra: str) -> subprocess.CompletedProcess:
    env = {**_env(env_paths), "MCP_ORIGIN_HEALTH_TRIES": "1", **extra}
    return subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True, timeout=300)


def _first_release(env_paths: dict[str, Path]) -> str:
    sha1 = subprocess.check_output(
        ["git", "-C", str(env_paths["work"]), "rev-parse", "usaspending/v1.0.0^{commit}"], text=True).strip()
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == sha1
    return sha1


def test_origin_switches_only_after_the_worker_runs_the_release(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    root = env_paths["root"]
    sha1 = _first_release(env_paths)
    sha2 = _release(env_paths, "usaspending/v1.0.1")

    # Worker not deployed yet (still on sha1): the image is built, nothing switches.
    _set_state(env_paths, worker={"usaspending": sha1})
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert "waiting for its Worker" in res.stdout
    state = _state(env_paths)
    assert state["images"][f"mcp-origin/usaspending:{sha2}"] == sha2  # pre-built
    assert state["images"]["mcp-origin/usaspending:live"] == sha1
    assert state["containers"]["usaspending"]["sha"] == sha1
    assert (root / "release" / "usaspending").read_text().strip() == sha1
    assert "https://usaspending.1102tools.com/health" in env_paths["calls_log"].read_text()
    # Worker unreachable: same.
    _set_state(env_paths, worker={})
    assert _run(env_paths).returncode == 0
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == sha1

    # Worker deployed: the Origin switches, keeps the old image as :prev, and accepts it once healthy.
    _set_state(env_paths, worker={"usaspending": sha2})
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert "the Worker runs usaspending/v1.0.1" in res.stdout and f"usaspending: live on {sha2}" in res.stdout
    state = _state(env_paths)
    assert state["containers"]["usaspending"]["sha"] == sha2
    assert state["images"]["mcp-origin/usaspending:prev"] == sha1
    assert (root / "release" / "usaspending").read_text().strip() == sha2
    assert not (root / ".applied-config" / "unverified" / "usaspending").exists()
    stamp = (root / ".applied-config" / "last-ok-run").read_text()
    assert "exit=0" in stamp
    assert not (root / ".applied-config" / "attention").exists()


def _merge_to_main(env_paths: dict[str, Path], note: str) -> str:
    work = env_paths["work"]
    (work / "deploy" / "usaspending" / "Dockerfile").write_text(f"FROM scratch\n# {note}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-qam", note], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
    return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()


def test_origin_follows_a_worker_deployed_from_main_without_a_tag(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    root = env_paths["root"]
    sha1 = _first_release(env_paths)
    main2 = _merge_to_main(env_paths, "fix")
    # hosted-fast-deploy.yml deployed main2 to the Worker: the Origin builds and switches to it.
    _set_state(env_paths, worker={"usaspending": main2})
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert f"usaspending: live on {main2}" in res.stdout
    state = _state(env_paths)
    assert state["containers"]["usaspending"]["sha"] == main2
    assert state["images"]["mcp-origin/usaspending:prev"] == sha1
    assert (root / "release" / "usaspending").read_text().strip() == main2

    # A Worker commit that is not on main is never followed.
    work = env_paths["work"]
    subprocess.run(["git", "-C", str(work), "checkout", "-qb", "side"], check=True)
    side = _merge_to_main(env_paths, "side")  # pushes main, unchanged; side stays local
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "side"], check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "main"], check=True)
    _set_state(env_paths, worker={"usaspending": side})
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == main2

    # A Worker on a main commit older than the newest tag: the tag rule applies (waits for the Worker).
    sha3 = _release(env_paths, "usaspending/v1.0.1")
    _set_state(env_paths, worker={"usaspending": sha1})
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert "waiting for its Worker" in res.stdout
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == main2
    _set_state(env_paths, worker={"usaspending": sha3})
    assert _run(env_paths).returncode == 0
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == sha3


def test_grants_gov_is_left_alone_until_created_then_follows_its_worker_and_no_tag(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    work = env_paths["work"]
    env = {**_env(env_paths), "MCP_ORIGIN_HEALTH_TRIES": "1"}

    def run(*slugs: str) -> subprocess.CompletedProcess:
        env_paths["calls_log"].write_text("", encoding="utf-8")
        return subprocess.run(["bash", str(UPDATE_SH), *slugs], env=env, capture_output=True, text=True, timeout=300)

    def commit(note: str) -> str:
        (work / "deploy" / "grants-gov" / "Dockerfile").write_text(f"FROM scratch\n# {note}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-qm", note], check=True)
        subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
        return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    # A `v*` tag from before grants-gov existed: building it would fail.
    subprocess.run(["git", "-C", str(work), "tag", "v1.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "v1.0.0"], check=True)
    (work / "deploy" / "grants-gov").mkdir()
    (work / "deploy" / "origin" / "sam-history").mkdir()  # a run of everything builds it too
    (work / "deploy" / "origin" / "sam-history" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    main1 = commit("one")

    # Never created on this host: nothing about it is built or started.
    res = run()
    assert res.returncode == 0, res.stderr
    calls = env_paths["calls_log"].read_text()
    assert "mcp-origin/grants-gov" not in calls and "up -d --no-deps grants-gov" not in calls
    assert "grants-gov" not in _state(env_paths)["containers"]

    # Created, but not in services.json yet (or its Worker is unreachable): not changed, and the run is fine.
    state = _state(env_paths)
    state["images"]["mcp-origin/grants-gov:live"] = main1
    state["containers"]["grants-gov"] = {"sha": main1, "status": "running"}
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")
    res = run()
    assert res.returncode == 0, res.stderr
    assert "grants-gov: no release tag and no Worker release on main; not changed" in res.stdout

    services = json.loads((work / "deploy" / "services.json").read_text())
    services["grants-gov"] = {"endpoint": "https://grants-gov.1102tools.com/mcp"}
    (work / "deploy" / "services.json").write_text(json.dumps(services), encoding="utf-8")
    main2 = commit("two")
    _set_state(env_paths, worker={"grants-gov": main2})
    res = run()
    assert res.returncode == 0, res.stderr
    assert f"grants-gov: live on {main2}" in res.stdout
    assert "--profile grants-gov up -d --no-deps grants-gov" in env_paths["calls_log"].read_text()
    state = _state(env_paths)
    assert state["containers"]["grants-gov"]["sha"] == main2
    assert state["images"]["mcp-origin/grants-gov:prev"] == main1

    # A newer `v*` tag does not move it: only its Worker does.
    commit("three")
    subprocess.run(["git", "-C", str(work), "tag", "v1.0.1"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "v1.0.1"], check=True)
    res = run("grants-gov")
    assert res.returncode == 0, res.stderr
    assert "building" not in res.stdout
    assert _state(env_paths)["containers"]["grants-gov"]["sha"] == main2


def test_origin_never_accepts_a_release_whose_health_check_failed(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    root = env_paths["root"]
    sha1 = _first_release(env_paths)
    sha2 = _release(env_paths, "usaspending/v1.0.1")
    _set_state(env_paths, worker={"usaspending": sha2}, origin_unhealthy=True)
    (root / ".applied-config" / "last-ok-run").unlink()
    for _ in range(2):  # the next run (container running on sha2) must check again, not accept it
        res = _run(env_paths)
        assert res.returncode == 1
        assert f"not healthy on {sha2}" in res.stderr
        assert (root / "release" / "usaspending").read_text().strip() == sha1
        assert (root / ".applied-config" / "unverified" / "usaspending").read_text().strip() == sha2
        assert not (root / ".applied-config" / "last-ok-run").exists()
    _set_state(env_paths, origin_unhealthy=False)
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert (root / "release" / "usaspending").read_text().strip() == sha2
    assert not (root / ".applied-config" / "unverified" / "usaspending").exists()


def test_a_worker_that_never_deploys_needs_a_look_and_the_override_switches(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    root = env_paths["root"]
    sha1 = _first_release(env_paths)
    sha2 = _release(env_paths, "usaspending/v1.0.1")
    _set_state(env_paths, worker={"usaspending": sha1})
    res = _run(env_paths, MCP_ORIGIN_WORKER_WAIT_MINUTES="0")
    assert res.returncode == 3
    assert "MCP_ORIGIN_FORCE_SWITCH=usaspending" in res.stderr
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == sha1
    assert "has not deployed usaspending/v1.0.1" in (root / ".applied-config" / "attention").read_text()
    assert "exit=3" in (root / ".applied-config" / "last-ok-run").read_text()
    # Held: left alone even with the override.
    (root / "hold").mkdir()
    (root / "hold" / "usaspending").touch()
    res = _run(env_paths, MCP_ORIGIN_FORCE_SWITCH="usaspending")
    assert "held" in res.stdout and _state(env_paths)["containers"]["usaspending"]["sha"] == sha1
    (root / "hold" / "usaspending").unlink()
    res = _run(env_paths, MCP_ORIGIN_FORCE_SWITCH="usaspending")
    assert res.returncode == 0, res.stderr
    assert "without waiting for the Worker" in res.stdout
    assert _state(env_paths)["containers"]["usaspending"]["sha"] == sha2
    assert not (root / ".applied-config" / "attention").exists()


def test_a_stopped_server_restarts_on_its_current_release_while_waiting(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    sha1 = _first_release(env_paths)
    sha2 = _release(env_paths, "usaspending/v1.0.1")
    state = _state(env_paths)
    state["containers"]["usaspending"]["status"] = "exited"
    state["worker"] = {"usaspending": sha1}
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert f"usaspending: live on {sha1}" in res.stdout
    assert _state(env_paths)["containers"]["usaspending"] == {"sha": sha1, "status": "running"}
    assert _state(env_paths)["images"]["mcp-origin/usaspending:live"] == sha1
    # The image built for the next release is kept for when its Worker deploys.
    removed = [line for line in env_paths["calls_log"].read_text().splitlines() if line.startswith("docker image rm")]
    assert not any(f"mcp-origin/usaspending:{sha2}" in line for line in removed), removed


def test_deleted_tags_are_pruned(tmp_path: Path) -> None:
    env_paths = _setup_fake_origin(tmp_path)
    sha1 = _first_release(env_paths)
    _release(env_paths, "usaspending/v1.0.1")
    _set_state(env_paths, worker={"usaspending": sha1})
    assert "waiting for its Worker" in _run(env_paths).stdout
    subprocess.run(["git", "-C", str(env_paths["work"]), "push", "-q", "origin", ":refs/tags/usaspending/v1.0.1"], check=True)
    res = _run(env_paths)
    assert res.returncode == 0, res.stderr
    assert "waiting" not in res.stdout
    tags = subprocess.check_output(["git", "-C", str(env_paths["repo"]), "tag"], text=True).split()
    assert tags == ["usaspending/v1.0.0"]


def test_install_units_needs_no_sudo_when_nothing_changed(tmp_path: Path) -> None:
    install = ROOT / "deploy" / "origin" / "install-units.sh"
    src, dest, bin_dir = tmp_path / "src", tmp_path / "dest", tmp_path / "bin"
    for d in (src, dest, bin_dir):
        d.mkdir()
    (src / "x.service").write_text("[Service]\nUser=origin\n", encoding="utf-8")
    run_user = subprocess.check_output(["id", "-un"], text=True).strip()
    (dest / "x.service").write_text(f"[Service]\nUser={run_user}\n", encoding="utf-8")
    (tmp_path / "run-user").write_text(run_user, encoding="utf-8")
    _make_executable(bin_dir / "sudo", f"#!/bin/sh\necho sudo >> {tmp_path / 'sudo.log'}\nexit 1\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "SYSTEMD_UNIT_DIR": str(dest),
           "MCP_ORIGIN_RUN_USER_FILE": str(tmp_path / "run-user"), "MCP_ORIGIN_ROOT": str(tmp_path)}
    res = subprocess.run(["bash", str(install), str(src)], env=env, capture_output=True, text=True)
    if run_user == "root":
        return
    assert res.returncode == 0, res.stderr
    assert not (tmp_path / "sudo.log").exists()


INSTALL_HOST_PACKAGES = ROOT / "deploy" / "origin" / "install-host-packages.sh"


def test_install_host_packages_installs_only_missing_and_skips_sudo_when_complete(tmp_path: Path) -> None:
    """2026-12-19: tesseract (the Acquisition.gov copy's OCR) comes back on a rebuilt host."""
    import pytest
    if os.geteuid() == 0:
        pytest.skip("runs as a non-root user so the sudo path is exercised")
    bin_dir, calls, installed = tmp_path / "bin", tmp_path / "calls.log", tmp_path / "installed"
    bin_dir.mkdir()
    installed.write_text("tesseract-ocr\n")
    _make_executable(bin_dir / "dpkg-query", f'#!/bin/sh\nfor p; do :; done\n'
                                             f'grep -qx "$p" {installed} && printf "install ok installed" && exit 0\nexit 1\n')
    _make_executable(bin_dir / "sudo", f'#!/bin/sh\necho "sudo $*" >> {calls}\n[ "$1" = -n ] && shift\nexec "$@"\n')
    _make_executable(bin_dir / "apt-get", f'#!/bin/sh\necho "apt-get $*" >> {calls}\n'
                                          f'[ "$1" = install ] && for p; do case $p in -*|install) ;; *) echo "$p" >> {installed} ;; esac; done\nexit 0\n')
    listing = tmp_path / "host-packages.txt"
    listing.write_text("# comment\ntesseract-ocr\ntesseract-ocr-eng  # English\n\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    out = subprocess.run(["bash", str(INSTALL_HOST_PACKAGES), str(listing)], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    log = calls.read_text()
    assert "apt-get install -y -q --no-install-recommends tesseract-ocr-eng" in log
    assert "install -y -q --no-install-recommends tesseract-ocr " not in log + " "

    calls.write_text("")
    out = subprocess.run(["bash", str(INSTALL_HOST_PACKAGES), str(listing)], env=env, capture_output=True, text=True)
    assert out.returncode == 0 and calls.read_text() == ""  # all installed: no sudo, no journal lines

    installed.write_text("")
    _make_executable(bin_dir / "sudo", "#!/bin/sh\nexit 1\n")
    out = subprocess.run(["bash", str(INSTALL_HOST_PACKAGES), str(listing)], env=env, capture_output=True, text=True)
    assert out.returncode != 0 and "needs root" in out.stderr


def test_update_sh_installs_host_packages_and_flags_a_failure() -> None:
    text = UPDATE_SH.read_text()
    assert 'bash "$ROOT/sync/install-host-packages.sh" "$ROOT/sync/host-packages.txt"' in text
    assert 'needs_look "host packages: install-host-packages.sh failed' in text


def _busy_function() -> str:
    text = UPDATE_SH.read_text()
    return text.split("# BEGIN usaspending_copy_busy\n", 1)[1].split("# END usaspending_copy_busy", 1)[0]


def test_updater_leaves_the_copy_alone_while_any_job_that_uses_it_runs(tmp_path: Path) -> None:
    """Owner-requested fix (2026-12-21): the updater waited only for usaspending-copy-sync, so a merge
    could restart the copy under the compare (11 errors on 2026-12-20), subawards, File C or ref-* jobs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    running = tmp_path / "running"
    calls = tmp_path / "calls"
    # A systemctl that lists the units in $running whose names match the patterns it is given.
    _make_executable(bin_dir / "systemctl", f"""#!/usr/bin/env python3
import fnmatch, sys
open({str(calls)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
pats = [a for a in sys.argv[1:] if not a.startswith("-") and a != "list-units"]
for unit in open({str(running)!r}).read().split():
    if any(fnmatch.fnmatch(unit, p) for p in pats):
        print(unit + " loaded activating start start Job")
""")
    script = _busy_function() + 'if busy=$(usaspending_copy_busy); then echo "busy:$busy"; else echo idle; fi\n'
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    for units, want in (("", "idle"), ("nginx.service", "idle"),
                        ("usaspending-copy-sync.service", "busy:usaspending-copy-sync.service"),
                        ("usaspending-copy-compare.service", "busy:usaspending-copy-compare.service"),
                        ("usaspending-copy-subawards.service", "busy:usaspending-copy-subawards.service"),
                        ("usaspending-copy-filec.service", "busy:usaspending-copy-filec.service"),
                        ("usaspending-ref-cfda.service", "busy:usaspending-ref-cfda.service")):
        running.write_text(units)
        out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True).stdout
        assert out.strip() == want, (units, out)
    assert "--state=active,activating,deactivating,reloading" in calls.read_text()
    # Both places that change the copy (its host scripts, its image and container) ask it.
    text = UPDATE_SH.read_text()
    assert text.count("busy=$(usaspending_copy_busy)") == 2
    assert "unit_active usaspending-copy-sync.service" not in text


def _ecfr_sync_env(tmp_path: Path, loader_exit: int) -> tuple[Path, Path, dict]:
    """ecfr-copy-sync.sh copied next to a stub copy-src.sh, with a fake uv as the loader."""
    here = tmp_path / "sync"
    here.mkdir()
    script = here / "ecfr-copy-sync.sh"
    script.write_text((ROOT / "deploy" / "origin" / "ecfr-copy-sync.sh").read_text())
    (here / "copy-src.sh").write_text("copy_src_ref() { echo origin/main; }\nstage_copy_src() { :; }\n")
    data = tmp_path / "ecfr-copy"
    (data / "db").mkdir(parents=True)
    (data / "db" / "ecfr.sqlite").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The fake loader writes --json's file, and fails a refresh/verify with loader_exit; lists succeed.
    _make_executable(bin_dir / "uv", f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
out = args[args.index("--json") + 1] if "--json" in args else None
if out:
    open(out, "w").write('{{"failed_titles": [{{"title": 48}}]}}')
sys.exit(0 if "lists" in args else {loader_exit})
""")
    # flock: held while $data/held exists (not every test machine has flock(1); this also keeps the test exact).
    _make_executable(bin_dir / "flock", f"#!/bin/sh\n[ ! -e {str(data / 'held')!r} ]\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ECFR_COPY_DIR": str(data),
           "MCP_ORIGIN_ROOT": str(tmp_path)}
    return script, data, env


def test_ecfr_sync_failed_title_fails_the_unit_without_a_stamp_and_still_saves_lists(tmp_path: Path) -> None:
    """Owner-requested fix (2026-12-21): a refresh or verify with a failed title exits 1 and writes no
    last-ok stamp (copy-health alarms on both); the refresh's saved lists are still updated."""
    script, data, env = _ecfr_sync_env(tmp_path, loader_exit=1)
    for command in ("refresh", "verify"):
        res = subprocess.run(["bash", str(script), command], env=env, capture_output=True, text=True)
        assert res.returncode == 1, res.stderr
        assert not (data / f"last-ok-{command}").exists()
        assert f"{command}: FAILED (exit 1)" in res.stderr
    assert (data / "last-ok-lists").exists()  # the refresh still saved the lists
    (tmp_path / "ok").mkdir()
    script, data, env = _ecfr_sync_env(tmp_path / "ok", loader_exit=0)
    res = subprocess.run(["bash", str(script), "verify"], env=env, capture_output=True, text=True)
    assert res.returncode == 0 and (data / "last-ok-verify").exists(), res.stderr


def test_ecfr_refresh_skipped_for_the_lock_writes_no_stamp(tmp_path: Path) -> None:
    script, data, env = _ecfr_sync_env(tmp_path, loader_exit=0)
    (data / "held").touch()  # verify or audit holds the lock
    res = subprocess.run(["bash", str(script), "refresh"], env=env, capture_output=True, text=True)
    assert res.returncode == 0 and "skipped" in res.stdout and "no last-ok-refresh stamp" in res.stdout
    assert not (data / "last-ok-refresh").exists()


def _signed_setup(tmp_path: Path) -> tuple[dict[str, Path], dict[str, str], Path]:
    env_paths = _setup_fake_origin(tmp_path)
    key = tmp_path / "approver"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    signers = tmp_path / "allowed_signers"
    signers.write_text('origin-approver namespaces="git" ' + key.with_suffix(".pub").read_text(encoding="utf-8"),
                       encoding="utf-8")
    sha = _signed_git(env_paths["work"], "rev-parse", "HEAD")
    state = json.loads(env_paths["state_file"].read_text(encoding="utf-8"))
    state["images"] = {f"mcp-origin/usaspending:{sha}": sha, "mcp-origin/usaspending:live": sha}
    state["containers"]["usaspending"] = {"sha": sha, "status": "running"}
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")
    return env_paths, {**_env(env_paths), "MCP_ORIGIN_SIGNERS": str(signers)}, key


def _signed_git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _push_gateway(env_paths: dict[str, Path], text: str) -> str:
    work = env_paths["work"]
    (work / "deploy" / "origin" / "gateway.conf.template").write_text(text, encoding="utf-8")
    _signed_git(work, "commit", "-qam", text.strip())
    _signed_git(work, "push", "-q", "origin", "main")
    return _signed_git(work, "rev-parse", "HEAD")


def _approve(env_paths: dict[str, Path], key: Path | None, commit: str, name: str = "origin-main") -> None:
    work = env_paths["work"]
    sign = ["-s"] if key else ["-a"]
    conf = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={key}.pub"] if key else []
    _signed_git(work, *conf, "tag", "-f", *sign, "-m", "approve", name, commit)
    _signed_git(work, "push", "-q", "-f", "origin", f"refs/tags/{name}:refs/approvals/main")
    _signed_git(work, "tag", "-d", name)


def _signed_run(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)


def _signed_installed(env_paths: dict[str, Path]) -> str:
    return (env_paths["root"] / "gateway.conf.template").read_text(encoding="utf-8")


def test_only_a_signed_commit_is_installed(tmp_path: Path) -> None:
    env_paths, env, key = _signed_setup(tmp_path)
    stranger = tmp_path / "stranger"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(stranger)], check=True)
    assert _signed_run(env).returncode == 0
    assert _signed_installed(env_paths) == "gateway v1\n"

    bad = _push_gateway(env_paths, "gateway v2\n")
    for approve in (lambda: None, lambda: _approve(env_paths, None, bad), lambda: _approve(env_paths, stranger, bad),
                    lambda: _approve(env_paths, key, bad, "something-else"),
                    lambda: _signed_git(env_paths["work"], "push", "-q", "-f", "origin", f"{bad}:refs/approvals/main")):
        approve()
        res = _signed_run(env)
        assert res.returncode == 0, res.stderr
        assert "is not signed yet" in res.stdout
        assert _signed_installed(env_paths) == "gateway v1\n"

    _approve(env_paths, key, bad)
    res = _signed_run(env)
    assert res.returncode == 0, res.stderr
    assert "main: accepted signed commit" in res.stdout
    assert _signed_installed(env_paths) == "gateway v2\n"


def test_an_old_approval_put_back_does_not_roll_back(tmp_path: Path) -> None:
    env_paths, env, key = _signed_setup(tmp_path)
    old = _push_gateway(env_paths, "gateway v2\n")
    new = _push_gateway(env_paths, "gateway v3\n")
    _approve(env_paths, key, new)
    _signed_run(env)
    _approve(env_paths, key, old)
    assert _signed_run(env).returncode == 0
    assert _signed_installed(env_paths) == "gateway v3\n"


def test_a_release_tag_on_an_unsigned_commit_is_not_built(tmp_path: Path) -> None:
    env_paths, env, key = _signed_setup(tmp_path)
    bad = _push_gateway(env_paths, "gateway v2\n")
    _signed_git(env_paths["work"], "tag", "usaspending/v9.9.9")
    _signed_git(env_paths["work"], "push", "-q", "origin", "usaspending/v9.9.9")
    state = json.loads(env_paths["state_file"].read_text(encoding="utf-8"))
    state["worker"] = {"usaspending": bad}
    env_paths["state_file"].write_text(json.dumps(state), encoding="utf-8")
    assert _signed_run(env).returncode == 0
    assert "docker build" not in env_paths["calls_log"].read_text(encoding="utf-8")
    _approve(env_paths, key, bad)
    assert f"usaspending: live on {bad}" in _signed_run(env).stdout


def test_unsigned_changes_are_reported_but_badges_are_not(tmp_path: Path) -> None:
    env_paths, env, _ = _signed_setup(tmp_path)
    env["MCP_ORIGIN_UNSIGNED_WAIT_MINUTES"] = "0"
    work = env_paths["work"]
    (work / "badges").mkdir()
    (work / "badges" / "x.json").write_text("{}\n", encoding="utf-8")
    _signed_git(work, "add", ".")
    _signed_git(work, "commit", "-qm", "badges")
    _signed_git(work, "push", "-q", "origin", "main")
    assert _signed_run(env).returncode == 0
    _push_gateway(env_paths, "gateway v2\n")
    assert _signed_run(env).returncode == 3
    attention = env_paths["root"] / ".applied-config" / "attention"
    assert "not signed" in attention.read_text(encoding="utf-8")


def test_a_missing_key_file_installs_nothing_new(tmp_path: Path) -> None:
    env_paths, env, key = _signed_setup(tmp_path)
    _signed_run(env)
    _approve(env_paths, key, _push_gateway(env_paths, "gateway v2\n"))
    env["MCP_ORIGIN_SIGNERS"] = str(tmp_path / "nowhere")
    assert _signed_run(env).returncode == 3
    assert _signed_installed(env_paths) == "gateway v1\n"
