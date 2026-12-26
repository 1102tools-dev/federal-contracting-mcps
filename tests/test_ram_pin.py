"""ram-pin.py: locks each database in memory, follows growth and replacement, and backs off when memory is short."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ram_pin", ROOT / "deploy" / "origin" / "ram-pin.py")
ram_pin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ram_pin)
PLENTY = lambda: 1 << 50  # noqa: E731


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "x.sqlite"
    path.write_bytes(b"a" * 40000)
    return path


def test_locks_once_and_keeps_an_unchanged_file(db):
    held = ram_pin.sync(str(db), None, PLENTY)
    assert held[:2] == (db.stat().st_ino, 40000)
    assert ram_pin.sync(str(db), held, PLENTY) is held
    ram_pin.release(held)


def test_a_grown_file_is_locked_to_its_new_end(db):
    held = ram_pin.sync(str(db), None, PLENTY)
    with db.open("ab") as f:
        f.write(b"b" * 40000)
    held = ram_pin.sync(str(db), held, PLENTY)
    assert held[1] == 80000
    ram_pin.release(held)


def test_a_replaced_file_is_followed(db, tmp_path):
    held = ram_pin.sync(str(db), None, PLENTY)
    new = tmp_path / "new"
    new.write_bytes(b"c" * 40000)
    new.replace(db)
    after = ram_pin.sync(str(db), held, PLENTY)
    assert after[0] == db.stat().st_ino != held[0]
    ram_pin.release(after)


def test_not_locked_when_memory_is_short(db):
    with pytest.raises(MemoryError):
        ram_pin.sync(str(db), None, lambda: ram_pin.RESERVE_BYTES + 39999)


def test_a_missing_file_is_let_go(db):
    held = ram_pin.sync(str(db), None, PLENTY)
    db.unlink()
    assert ram_pin.sync(str(db), held, PLENTY) is None


def test_the_updater_installs_it():
    assert '"deploy/origin/ram-pin.py:ram-pin.py"' in (ROOT / "deploy/origin/update.sh").read_text()
