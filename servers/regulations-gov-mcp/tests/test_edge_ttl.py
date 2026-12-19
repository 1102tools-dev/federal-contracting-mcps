"""The access-status tool's answer is kept at the edge at most a minute."""
from regulationsgov_mcp.http import create_app


def test_access_status_edge_ttl_is_capped():
    assert create_app().edge_ttl_caps == {"get_access_status": 60}
