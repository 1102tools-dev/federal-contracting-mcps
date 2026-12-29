"""The per-location REQUEST_LIMITER refuses at once, with no waiting line, and counts every request (connects, tool
lists and cache hits too). It must sit far above the exact per-address tool-call limit (120 a minute on
USAspending, 600 on the others, which wait in line), so a classroom on one address waits for its turn instead of being turned away (2026-12-21 sweep: at 240 a
minute a class of about 40 could hit it)."""
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVERS = ["sam-gov", "usaspending", "ecfr", "acquisition-gov", "grants-gov"]
EXACT_PER_MINUTE = {"sam-gov": 600, "usaspending": 120, "ecfr": 600, "acquisition-gov": 600, "grants-gov": 3000}


def _limits(text: str) -> list[int]:
    return [int(m) for m in re.findall(r'"name": "REQUEST_LIMITER",\s*"namespace_id": "\d+",\s*"simple": \{\s*"limit": (\d+)', text)]


@pytest.mark.parametrize("server", SERVERS)
def test_flood_guard_far_above_the_waiting_line(server):
    limits = _limits((ROOT / "deploy" / server / "wrangler.jsonc").read_text())
    assert limits, f"{server}: no REQUEST_LIMITER found"
    assert all(n >= 10 * EXACT_PER_MINUTE[server] for n in limits), f"{server}: REQUEST_LIMITER {limits}"


SHARED_PER_MINUTE = {"sam-gov": 1500, "ecfr": 3000, "acquisition-gov": 3000, "grants-gov": 15000}


@pytest.mark.parametrize("server", list(SHARED_PER_MINUTE))
def test_ai_platform_guard_far_above_its_shared_line(server):
    text = (ROOT / "deploy" / server / "wrangler.jsonc").read_text()
    limits = [int(m) for m in re.findall(r'"name": "AI_LIMITER",\s*"namespace_id": "\d+",\s*"simple": \{\s*"limit": (\d+)', text)]
    assert len(limits) == 2 and all(n >= 10 * SHARED_PER_MINUTE[server] for n in limits), limits
