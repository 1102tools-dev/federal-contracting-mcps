#!/usr/bin/env bash
# Refreshes one origin-server copy with its repo loader (`--local`), the same
# code the D1 loads used: GSA Per Diem and BLS OEWS from the files bundled in
# their packages (a no-op until a data refresh is released), Acquisition.gov
# from the live site, 3 seconds between requests. The loader and its package
# come from the commit the matching server container runs (see copy-src.sh);
# update.sh also fetches the files this reads, because this unit may not write
# to the checkout. Usage:
#   copy-sync.sh acquisition-gov|acquisition-gov-raw
#
# acquisition-gov: when the parser version stored with the current snapshot is
# not the loader's (a release changed the parsing code; see PARSER_VERSION), the loader
# first re-parses every stored PDF offline from the raw cache
# ($ACQ_RAW_CACHE, read-only here), then runs the normal daily pass, so the copy
# never mixes old and new parses. If the raw cache cannot serve the re-parse,
# it re-reads every PDF from the site instead (--full, about 75 minutes).
# Pages with no usable text layer are read with OCR on every load; see
# ACQUISITION_GOV_REQUIRE_OCR below.
# acquisition-gov-raw: the weekly raw-cache sync (scripts/sync_acquisition_gov_raw_cache.py)
# from the same commit. Both share one request budget toward www.acquisition.gov
# ($ACQ_PACING_DIR, the package's cross-process pacer).
set -euo pipefail
slug=${1:?usage: copy-sync.sh <slug>}
case "$slug" in
  acquisition-gov|acquisition-gov-raw) ;;
  *) echo "unknown copy $slug" >&2; exit 2 ;;
esac
ROOT=${MCP_ORIGIN_ROOT:-/opt/mcp-origin}
REPO=$ROOT/repo
ACQ_RAW_CACHE=${ACQ_RAW_CACHE:-/var/lib/acquisition-gov-raw}
ACQ_PACING_DIR=${ACQ_PACING_DIR:-/var/lib/acquisition-gov-copy/pacing}

# shellcheck source=deploy/origin/copy-src.sh
. "$(dirname "$0")/copy-src.sh"

if [[ $slug == acquisition-gov-raw ]]; then
  DATA=$ACQ_RAW_CACHE
  [[ -f $DATA/manifest.json ]] || { echo "no raw cache at $DATA; seed it first" >&2; exit 1; }
  src=$DATA/src
  COPY_SRC_REF=$(copy_src_ref "$ROOT" acquisition-gov) stage_copy_src "$REPO" "$src" \
    scripts/sync_acquisition_gov_raw_cache.py scripts/load_acquisition_gov.py servers/acquisition-gov-mcp
  export UV_PROJECT_ENVIRONMENT=$DATA/venv FEDERAL_API_PACING_DIR=$ACQ_PACING_DIR
  mkdir -p "$ACQ_PACING_DIR"
  exec uv run -q --frozen --python 3.12 --project "$src/servers/acquisition-gov-mcp" \
    python "$src/scripts/sync_acquisition_gov_raw_cache.py" --raw-cache "$DATA"
fi

DATA=/var/lib/$slug-copy
DB=$DATA/db/$slug.sqlite
loader=scripts/load_${slug//-/_}.py
[[ -f $DB ]] || { echo "no copy at $DB; seed it first" >&2; exit 1; }

src=$DATA/src
COPY_SRC_REF=$(copy_src_ref "$ROOT" "$slug") stage_copy_src "$REPO" "$src" \
  "$loader" "deploy/$slug/schema.sql" "servers/$slug-mcp"

export UV_PROJECT_ENVIRONMENT=$DATA/venv
run_loader() {
  uv run -q --frozen --python 3.12 --project "$src/servers/$slug-mcp" python "$src/$loader" --local "$DB" "$@"
}

if [[ $slug == acquisition-gov ]]; then
  export FEDERAL_API_PACING_DIR=$ACQ_PACING_DIR
  # Every load reads pages without a usable text layer with OCR (tesseract from
  # host-packages.txt, pypdfium2 from the package's default dependency groups).
  # A loader that cannot run OCR exits non-zero instead of skipping it; older
  # loaders ignore the variable.
  export ACQUISITION_GOV_REQUIRE_OCR=1
  mkdir -p "$ACQ_PACING_DIR"
  stored=$(python3 -I - "$DB" <<'PY'
import json, sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
row = db.execute("SELECT s.stats FROM meta m JOIN snapshots s ON s.id = CAST(m.value AS INTEGER) "
                 "WHERE m.key = 'current'").fetchone()
print(json.loads(row[0] or "{}").get("parser_version", "") if row else "")
PY
)
  wanted=$(uv run -q --frozen --python 3.12 --project "$src/servers/$slug-mcp" python -c \
    'import sys; sys.path.insert(0, sys.argv[1]); import load_acquisition_gov as l; print(l.PARSER_VERSION)' \
    "$src/scripts")
  # parser_matches also accepts stamps from before the version followed the parsing code.
  same=$(uv run -q --frozen --python 3.12 --project "$src/servers/$slug-mcp" python -c \
    'import sys; sys.path.insert(0, sys.argv[1]); import load_acquisition_gov as l; m = getattr(l, "parser_matches", lambda s: s == l.PARSER_VERSION); print(int(m(sys.argv[2])))' \
    "$src/scripts" "$stored")
  if [[ -n $stored && $same != 1 ]]; then
    echo "parser: the copy was parsed by $stored, the loader is $wanted; re-parsing every stored PDF"
    if [[ -f $ACQ_RAW_CACHE/manifest.json ]] && run_loader --raw-cache "$ACQ_RAW_CACHE" --reparse > "$DATA/last-reparse.json.new"; then
      mv -f "$DATA/last-reparse.json.new" "$DATA/last-reparse.json"
      echo "parser: re-parsed from the raw cache: $(tr -d '\n' < "$DATA/last-reparse.json")"
    else
      rm -f "$DATA/last-reparse.json.new"
      echo "parser: the raw cache could not serve a re-parse; re-reading every PDF from the site (--full)" >&2
      run_loader --full > "$DATA/last-refresh.json.new"
      mv -f "$DATA/last-refresh.json.new" "$DATA/last-refresh.json"
      touch "$DATA/last-ok"
      echo "refresh: $(cat "$DATA/last-refresh.json")"
      exit 0
    fi
  fi
fi

run_loader > "$DATA/last-refresh.json.new"
mv -f "$DATA/last-refresh.json.new" "$DATA/last-refresh.json"
# Written only after a successful run; the origin copy check alarms when it ages.
touch "$DATA/last-ok"
echo "refresh: $(cat "$DATA/last-refresh.json")"
