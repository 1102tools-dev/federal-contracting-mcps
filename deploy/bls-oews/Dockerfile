# The bls-oews server on the origin server (deploy/origin/compose.yaml): the
# Worker's own TypeScript, run by Node over a local SQLite copy of its data
# (src/origin.ts, deploy/shared/origin-node.ts). Built by deploy/origin/update.sh
# from the bls-oews release tag; no npm packages.
FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8
ARG RELEASE_SHA=development
ENV RELEASE_SHA=$RELEASE_SHA NODE_ENV=production COPY_DB=/data/bls-oews.sqlite
WORKDIR /app
COPY servers/bls-oews-mcp/server.json servers/bls-oews-mcp/server.json
COPY deploy/shared deploy/shared
COPY deploy/bls-oews/package.json deploy/bls-oews/tools-contract.json deploy/bls-oews/
COPY deploy/bls-oews/src deploy/bls-oews/src
USER node
EXPOSE 8080
CMD ["node", "--disable-warning=ExperimentalWarning", "deploy/bls-oews/src/origin.ts"]
