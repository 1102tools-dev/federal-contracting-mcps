# The eCFR server on the origin server (deploy/origin/compose.yaml): the
# Worker's own TypeScript, run by Node over a local SQLite copy (src/origin.ts).
# Built by deploy/origin/update.sh from the ecfr release tag; no npm packages.
FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8
ARG RELEASE_SHA=development
ENV RELEASE_SHA=$RELEASE_SHA NODE_ENV=production ECFR_COPY_DB=/data/ecfr.sqlite
WORKDIR /app
COPY servers/ecfr-mcp/server.json servers/ecfr-mcp/server.json
COPY deploy/shared deploy/shared
COPY deploy/ecfr/package.json deploy/ecfr/tools-contract.json deploy/ecfr/tools-hosted.json deploy/ecfr/
COPY deploy/ecfr/src deploy/ecfr/src
USER node
EXPOSE 8080
CMD ["node", "--disable-warning=ExperimentalWarning", "deploy/ecfr/src/origin.ts"]
