# The acquisition-gov server on the origin server (deploy/origin/compose.yaml): the
# Worker's own TypeScript, run by Node over a local SQLite copy of its data
# (src/origin.ts, deploy/shared/origin-node.ts). Built by deploy/origin/update.sh
# from the acquisition-gov release tag; no npm packages.
FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8
ARG RELEASE_SHA=development
ENV RELEASE_SHA=$RELEASE_SHA NODE_ENV=production COPY_DB=/data/acquisition-gov.sqlite
WORKDIR /app
COPY servers/acquisition-gov-mcp/server.json servers/acquisition-gov-mcp/server.json
COPY servers/acquisition-gov-mcp/src/acquisition_gov_mcp/deviation_overrides.json servers/acquisition-gov-mcp/src/acquisition_gov_mcp/deviation_overrides.json
COPY deploy/shared deploy/shared
COPY deploy/acquisition-gov/package.json deploy/acquisition-gov/tools-contract.json deploy/acquisition-gov/
COPY deploy/acquisition-gov/src deploy/acquisition-gov/src
USER node
EXPOSE 8080
CMD ["node", "--disable-warning=ExperimentalWarning", "deploy/acquisition-gov/src/origin.ts"]
