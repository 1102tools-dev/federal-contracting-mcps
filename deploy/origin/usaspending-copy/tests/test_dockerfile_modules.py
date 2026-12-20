import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent.parent


def test_every_local_module_server_imports_is_in_the_image():
    docker = (HERE / "Dockerfile").read_text()
    copied = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\.py", docker))
    local = {p.stem for p in HERE.glob("*.py")}
    imported = set(re.findall(r"^\s*import ([A-Za-z_][A-Za-z0-9_]*)", (HERE / "server.py").read_text(), re.M))
    imported |= set(re.findall(r"^\s*from ([A-Za-z_][A-Za-z0-9_]*) import", (HERE / "server.py").read_text(), re.M))
    missing = sorted((imported & local) - copied)
    assert not missing, f"server.py imports {missing} but the Dockerfile does not copy them"
