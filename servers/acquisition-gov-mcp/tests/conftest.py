from pathlib import Path

import pytest

import acquisition_gov_mcp.server as server


@pytest.fixture(autouse=True)
def _reset_server_caches():
    server.clear_caches()
    server._prefer_system_curl_until = 0.0
    yield
    server.clear_caches()
    server._prefer_system_curl_until = 0.0


@pytest.fixture
def fixtures() -> Path:
    return Path(__file__).parent / "fixtures"

