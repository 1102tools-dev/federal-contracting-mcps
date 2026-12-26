"""The servers run on the big cores and the background jobs on the small ones, with no overlap."""
import re
from pathlib import Path

ORIGIN = Path(__file__).resolve().parents[1] / "deploy" / "origin"
NOT_BACKGROUND = {"cloudflared-mcp", "mcp-origin-firewall", "origin-copy-check", "pcie-aer-quiet", "sam-history-recovery"}


def test_every_background_unit_stays_on_the_small_cores():
    for unit in ORIGIN.glob("*.service"):
        if unit.stem not in NOT_BACKGROUND:
            assert re.findall(r"^AllowedCPUs=(.*)$", unit.read_text(), re.M) == ["12-19"], unit.name


def test_every_server_but_the_usaspending_copy_stays_on_the_big_cores():
    text = (ORIGIN / "compose.yaml").read_text()
    shared, services = text.split("\nservices:\n")
    assert 'cpuset: "0-11"' in shared
    blocks = re.split(r"^  ([a-z-]+):\n", services.split("\nnetworks:\n")[0], flags=re.M)[1:]
    pinned = {name for name, body in zip(blocks[::2], blocks[1::2]) if 'cpuset: "0-11"' in body or "<<: *server" in body}
    assert set(blocks[::2]) - pinned == {"usaspending-copy"}
