FROM python:3.12-slim

# federal-register-mcp: stdio MCP server for federal contracting data
# Glama-compatible: container starts the server on stdio for introspection.

RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir tzdata federal-register-mcp==1.0.24

# Stdio transport: server reads JSON-RPC from stdin, writes to stdout.
CMD ["federal-register-mcp"]
