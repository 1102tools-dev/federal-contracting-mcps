"""The image copies every local module the server imports (a module left out of the Dockerfile's COPY line
starts a container that cannot import server.py and restarts in a loop)."""
import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _copied() -> set[str]:
    text = open(os.path.join(HERE, "Dockerfile")).read().replace("\\\n", " ")
    return {name for line in text.splitlines() if line.startswith("COPY ")
            for name in line.split()[1:-1]}


def _local_imports(module: str, seen: set[str]) -> set[str]:
    if module in seen:
        return seen
    seen.add(module)
    src = open(os.path.join(HERE, module)).read()
    for name in re.findall(r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z_0-9]*)", src, re.M):
        if os.path.exists(os.path.join(HERE, name + ".py")):
            _local_imports(name + ".py", seen)
    return seen


def test_dockerfile_copies_every_module_server_imports():
    missing = _local_imports("server.py", set()) - _copied()
    assert not missing, f"Dockerfile COPY lacks {sorted(missing)}"
