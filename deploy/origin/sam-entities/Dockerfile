# SQLite 3.46 in this image reads the name index's contentless-delete FTS5 tables.
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ARG RELEASE_SHA=development
ENV RELEASE_SHA=$RELEASE_SHA \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SAM_ENTITIES_DB=/data/sam-entities.sqlite
WORKDIR /app
RUN pip install --no-cache-dir 'starlette>=0.45,<1' 'uvicorn>=0.34,<1'
COPY server.py ./server.py
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--timeout-keep-alive", "30"]
