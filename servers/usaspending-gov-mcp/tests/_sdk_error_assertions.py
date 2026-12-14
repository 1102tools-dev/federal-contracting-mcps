"""Check unexpected failure internals without treating them as client guidance."""
from mcp.server.mcpserver import exceptions as sdk_errors


def unexpected_source_error_text(error, tool):
    """Require expected 4xx upstream validation rejections to stay visible to clients.

    _cached raises UpstreamValidationError (a ToolError subclass) on HTTP 4xx so
    actionable _format_http_error guidance is never masked as 'Error executing tool'
    under MCP SDK 2.3+.
    """
    assert isinstance(error, sdk_errors.ToolError)
    err = error
    while err is not None and type(err).__name__ != 'UpstreamValidationError':
        err = err.__cause__
    assert err is not None, f'{tool}: expected UpstreamValidationError, got {error!r}'
    assert isinstance(err, sdk_errors.ToolError)
    text = str(err)
    assert text in str(error)
    assert str(error) != f'Error executing tool {tool}'
    return text


def government_error_text(error, tool):
    """Require a visible government-side message (not the SDK's hidden wrapper).

    Outages, rate limits and garbled answers from USASpending are raised as
    GovernmentApiError, a ToolError, so the client sees the plain message.
    """
    assert isinstance(error, sdk_errors.ToolError)
    gov = error
    while gov is not None and type(gov).__name__ != 'GovernmentApiError':
        gov = gov.__cause__
    assert gov is not None, f'{tool}: expected GovernmentApiError, got {error!r}'
    assert isinstance(gov, sdk_errors.ToolError)
    text = str(gov)
    assert text in str(error)
    assert f'Error executing tool {tool}' != str(error)
    return text
