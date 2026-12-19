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
    (work / "deploy" / "origin" / "regulations_key.py").write_text("# key v1\n", encoding="utf-8")
    (work / "deploy" / "usaspending" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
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

    # Fake curl returning the running container's sha
    _make_executable(
        bin_dir / "curl",
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
host = ""
for i, a in enumerate(sys.argv):
    if a == "-H" and i + 1 < len(sys.argv) and sys.argv[i + 1].startswith("Host:"):
        host = sys.argv[i + 1].split(":", 1)[1].strip()
slug = host.split("-origin.", 1)[0]
c = state["containers"].get(slug)
if c and c["status"] == "running":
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
    res = _stage(repo, src)
    assert res.returncode == 0 and "staged last time" in res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v1')\n"

    subprocess.run(["bash", str(UPDATE_SH), "usaspending"], env=env, capture_output=True, text=True)
    res = _stage(repo, src)
    assert res.returncode == 0 and not res.stderr, res.stderr
    assert (src / "scripts" / "load_x.py").read_text() == "print('v2')\n"
