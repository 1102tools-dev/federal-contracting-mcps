"""The freshness tool's answer is kept at the edge at most a minute."""
from usaspending_gov_mcp.http import create_app


def test_awards_last_updated_edge_ttl_is_capped():
    assert create_app().edge_ttl_caps == {"awards_last_updated": 60}
