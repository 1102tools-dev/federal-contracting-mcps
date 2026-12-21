FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ARG RELEASE_SHA=development
ENV RELEASE_SHA=$RELEASE_SHA \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    USASPENDING_COPY_DIR=/data
WORKDIR /app
# One image builds the copy (load.py, build_assistance.py, build_filec.py and build_subawards.py) and serves it
# (server.py with assistance.py, filec.py, subawards.py, dumpdb.py and ref_answers.py, read-only). dump_restore.py and
# build_dump.py turn USAspending's database download into the file dumpdb.py reads.
RUN pip install --no-cache-dir 'duckdb==2.0.1' 'starlette>=0.45,<1' 'uvicorn>=0.34,<1'
COPY load.py server.py award_detail.py assistance.py build_assistance.py filec.py build_filec.py subawards.py build_subawards.py \
     ref_answers.py dump_tables.py dump_restore.py build_dump.py dumpdb.py ./
EXPOSE 8080
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--timeout-keep-alive", "30"]
