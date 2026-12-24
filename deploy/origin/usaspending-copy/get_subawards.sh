#!/bin/bash
# Subaward bulk downloads in small windows (USAspending's generator fails on a whole fiscal year, e.g. FY2011's
# ~43k rows with a generic "An error occurred"). build_subawards.py turns them into the copy's subaward file.
#
#   get_subawards.sh DIR                     quarters of FY2011 through the current fiscal year
#   YEARS="2011 2012" get_subawards.sh DIR   those fiscal years only
#   WINDOW=month get_subawards.sh DIR        month windows from the start
#   TAIL=1 get_subawards.sh DIR              also the window not yet ended: from the start of the current quarter
#                                            (month with WINDOW=month) through 366 days later (the most USAspending
#                                            allows), so subawards dated this quarter, or later, are in a file too.
#                                            Labelled TAIL{start}_{end}_{today}: asked once a day, never "done" for
#                                            good; build_subawards.py uses the newest.
#   REFRESH=1 get_subawards.sh DIR           the tiered refresh (usaspending-copy-subawards.timer, daily): after the
#                                            ordinary pass (windows that ended and were never asked), asks again the
#                                            windows build_subawards.py plan says are due: the tail and windows that
#                                            ended within 183 days every 2 days, within two years weekly, older every
#                                            28 days (at most MAX_PER_RUN, default 12, warm and cold ones a run). A
#                                            window asked again gets a new done.log line and zip; the build uses only
#                                            the newest, so a window is replaced whole. A refreshed window that fails
#                                            keeps its older zip (no split into months: they would overlap it).
#   BUILD=1 (with REFRESH=1 or not)          then, when done.log is newer than OUT (default subawards.duckdb in
#                                            DIR): build_subawards.py build in the copy's image (IMAGE, no network;
#                                            BUILD_LOCAL=1: with this python3), and after a good build
#                                            build_subawards.py prune (replaced zips to zips-superseded/, one kept
#                                            per window). The live file changes only by the build's rename.
#
# DIR/zips/  FY2011Q1_<USAspending's file name>.zip (FY2011P01_... for month windows; P01 = October)
# DIR/done.log  "done LABEL ROWS rows FILE MB" or "empty LABEL": a window listed there is never asked again (a
#               "done FY{N} ..." line from the old whole-year script skips that whole year)
# DIR/run.log   requests, failures, the stop reason
#
# Rules: one request at a time, never parallel; at least GAP seconds (default 3, never under 2) between any two
# requests, status polls and downloads included; a 403, a 429 or "Access Denied" stops at once (exit 2); waits while
# another USAspending job runs (the contracts sync, compare, reference refreshes, the File C refresh) or the pause
# file exists. Only windows that ended before today are asked (a partial window would be marked done). A quarter
# whose generation fails is asked again as its three months; a month that fails is logged and skipped (exit 1 at
# the end; the next run asks it again). Each zip is checked (zipfile.testzip, holds a CSV) before it counts.
# MAX_WAIT_MIN: stop (exit 4) after waiting that many minutes in all for other jobs (default: no limit).
#
# Exit: 0 done; 1 some windows failed (built anyway with BUILD=1, their older zips used); 2 blocked; 3 another run
# holds DIR's lock; 4 waited too long; 6 build failed (the live file stays).
set -u
DIR=${1:?usage: get_subawards.sh DIR}
SCRIPTS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
PY=${PYTHON:-python3}
cd "$DIR" || exit 1
mkdir -p zips
if command -v flock >/dev/null 2>&1; then
  exec 9>.get_subawards.lock
  flock -n 9 || { echo "another get_subawards.sh run holds $DIR"; exit 3; }
fi
UA="1102tools-audit/1"
API=${USASPENDING_API:-https://api.usaspending.gov}
GAP=${GAP:-3}
[ "$GAP" -ge 2 ] 2>/dev/null || GAP=2
WINDOW=${WINDOW:-quarter}
PAUSE=${PAUSE_FILE:-/run/usaspending-pause}
TODAY=${TODAY:-$(date -u +%F)}
last=0
failed=0
waited=0

busy() {
  [ -e "$PAUSE" ] && return 0
  for u in usaspending-copy-sync usaspending-copy-compare usaspending-copy-filec usaspending-ref-toptier usaspending-ref-cfda usaspending-ref-glossary; do
    case "$(systemctl show -p ActiveState --value "$u" 2>/dev/null)" in active|activating|reloading) return 0;; esac
  done
  return 1
}
note() { echo "$(date +%T) $*" | tee -a run.log; }
jget() { python3 -c "import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    sys.exit(1)
print($1)"; }
# pace: wait for other jobs, then until GAP seconds have passed since the last request.
pace() {
  while busy; do
    if [ -n "${MAX_WAIT_MIN:-}" ] && [ "$waited" -ge $((MAX_WAIT_MIN * 60)) ]; then
      note "other USAspending jobs stayed active past MAX_WAIT_MIN ($MAX_WAIT_MIN); stopping (the next run resumes)"
      exit 4
    fi
    sleep 60; waited=$((waited + 60))
  done
  local now; now=$(date +%s)
  if [ $((now - last)) -lt "$GAP" ]; then sleep $((GAP - (now - last))); fi
  last=$(date +%s)
}
blocked() { note "BLOCKED ($1), stopping"; exit 2; }
# call METHOD URL [BODY]: the answer's body in RESP; stops on a block. Not run in a subshell, so the pacing clock
# and the stop reach the main script.
call() {
  pace
  local out code
  if [ -n "${3:-}" ]; then
    out=$(curl -s -A "$UA" -w '\n%{http_code}' -X "$1" "$2" -H "Content-Type: application/json" -d "$3")
  else
    out=$(curl -s -A "$UA" -w '\n%{http_code}' "$2")
  fi
  code=${out##*$'\n'}; RESP=${out%$'\n'*}
  case "$code" in 403|429) blocked "HTTP $code";; esac
  case "$RESP" in *"Access Denied"*) blocked "Access Denied";; esac
}
done_already() { grep -qE "^(done|empty) $1( |\$)" done.log 2>/dev/null; }
# windows FY KIND: "LABEL START END" lines for the fiscal year (KIND quarter or month), ended before TODAY.
windows() {
  python3 - "$1" "$2" "$TODAY" <<'PY'
import calendar, datetime as dt, sys
fy, kind, today = int(sys.argv[1]), sys.argv[2], dt.date.fromisoformat(sys.argv[3])
months = [(fy - 1, m) for m in (10, 11, 12)] + [(fy, m) for m in range(1, 10)]
step = 3 if kind == "quarter" else 1
for i in range(0, 12, step):
    (y0, m0), (y1, m1) = months[i], months[i + step - 1]
    start, end = dt.date(y0, m0, 1), dt.date(y1, m1, calendar.monthrange(y1, m1)[1])
    label = f"FY{fy}Q{i // 3 + 1}" if kind == "quarter" else f"FY{fy}P{i + 1:02d}"
    if end < today:
        print(label, start, end)
PY
}
# fetch LABEL START END: 0 done or empty, 1 generation or download failed (a block exits the script).
fetch() {
  local label=$1 s=$2 e=$3 body r su st s2 n=0 rows url f
  body="{\"filters\":{\"sub_award_types\":[\"procurement\",\"grant\"],\"date_type\":\"action_date\",\"date_range\":{\"start_date\":\"$s\",\"end_date\":\"$e\"},\"agencies\":[{\"type\":\"awarding\",\"tier\":\"toptier\",\"name\":\"All\"}]},\"file_format\":\"csv\"}"
  call POST "$API/api/v2/bulk_download/awards/" "$body"; r=$RESP
  su=$(printf '%s' "$r" | jget 'd["status_url"]') || { note "$label request failed: ${r:0:200}"; return 1; }
  note "$label requested ($s to $e)"
  while :; do
    n=$((n+1))
    if [ "$n" -le 6 ]; then sleep 5; else sleep 30; fi
    call GET "$su"; st=$RESP
    s2=$(printf '%s' "$st" | jget 'd["status"], d.get("total_rows"), d.get("file_url")')
    case "$s2" in
      finished*) break ;;
      failed*) note "$label FAILED ${st:0:160}"; return 1 ;;
    esac
  done
  set -- $s2; rows=$2; url=$3
  if [ "$rows" = "0" ]; then echo "empty $label $(date -u +%Y-%m-%dT%H:%M:%SZ)" >> done.log; note "$label empty"; return 0; fi
  f="zips/${label}_$(basename "$url")"
  pace
  if curl -s -f -A "$UA" -o "$f.part" "$url" && ! grep -q "Access Denied" "$f.part" \
     && python3 -c "import zipfile,sys; z=zipfile.ZipFile(sys.argv[1]); sys.exit(z.testzip() is not None or not any(n.lower().endswith('.csv') for n in z.namelist()))" "$f.part"; then
    mv "$f.part" "$f"
    echo "done $label $rows rows $f $(du -m "$f" | cut -f1) MB" >> done.log
    note "$label done, $rows rows"
    return 0
  fi
  grep -q "Access Denied" "$f.part" 2>/dev/null && { rm -f "$f.part"; blocked "Access Denied on download"; }
  rm -f "$f.part"
  note "$label download failed"
  return 1
}

# tail_window: "START END" of the window not yet ended (TAIL=1).
tail_window() {
  python3 - "$TODAY" "$WINDOW" <<'PY'
import datetime as dt, sys
t, kind = dt.date.fromisoformat(sys.argv[1]), sys.argv[2]
if kind == "quarter":
    m = t.month - (t.month - 10) % 3   # fiscal quarters start in October, January, April and July
    start = dt.date(t.year, m, 1)
else:
    start = t.replace(day=1)
print(start, start + dt.timedelta(days=366))
PY
}

cur=$(python3 -c "import datetime as d,sys; t=d.date.fromisoformat(sys.argv[1]); print(t.year + (t.month >= 10))" "$TODAY")
YEARS=${YEARS:-$(seq 2011 "$cur")}
for fy in $YEARS; do
  # A whole year fetched earlier in one piece (done.log "done FY2012 ...") needs no windows.
  done_already "FY$fy" && continue
  while read -r -u 3 label s e; do
    [ -n "$label" ] || continue
    done_already "$label" && continue
    if [ "$WINDOW" = quarter ]; then
      q=${label#FY????Q}
      # A quarter already fetched as months (after an earlier failure) needs nothing more.
      mdone=0
      for p in $(( (q-1)*3+1 )) $(( (q-1)*3+2 )) $(( (q-1)*3+3 )); do
        done_already "$(printf 'FY%sP%02d' "$fy" "$p")" && mdone=$((mdone+1))
      done
      [ "$mdone" = 3 ] && continue
      [ "$mdone" = 0 ] && fetch "$label" "$s" "$e" && continue
      note "$label: asking its months instead"
      months=$(printf ' FY%sP%02d' "$fy" $(( (q-1)*3+1 )) "$fy" $(( (q-1)*3+2 )) "$fy" $(( (q-1)*3+3 )))
      while read -r -u 4 ml ms me; do
        case "$months " in *" $ml "*) ;; *) continue ;; esac
        done_already "$ml" && continue
        fetch "$ml" "$ms" "$me" || failed=$((failed+1))
      done 4< <(windows "$fy" month)
    else
      fetch "$label" "$s" "$e" || failed=$((failed+1))
    fi
  done 3< <(windows "$fy" "$WINDOW")
  note "FY$fy pass finished"
done
if [ "${REFRESH:-0}" = 1 ]; then
  # The windows due today by their tier (build_subawards.py plan; stdlib only, reads done.log, asks nothing).
  if ! plan=$("$PY" -I "$SCRIPTS/build_subawards.py" plan . --today "$TODAY" --max "${MAX_PER_RUN:-12}" --window "$WINDOW" 2>plan.err); then
    note "plan failed: $(head -c 300 plan.err)"; exit 1
  fi
  note "refresh: $(grep -c . <<<"$plan") windows due; $(tail -c 600 plan.err)"
  while read -r -u 5 label s e; do
    [ -n "$label" ] || continue
    if [ "$label" = TAIL ]; then
      label="TAIL${s}_${e}_${TODAY}"
      done_already "$label" && continue
    fi
    fetch "$label" "$s" "$e" || failed=$((failed+1))
  done 5<<<"$plan"
elif [ "${TAIL:-0}" = 1 ]; then
  read -r ts te < <(tail_window)
  label="TAIL${ts}_${te}_${TODAY}"
  done_already "$label" || fetch "$label" "$ts" "$te" || failed=$((failed+1))
fi
if [ "${BUILD:-0}" = 1 ]; then
  OUT=${OUT:-subawards.duckdb}
  if [ -e "$OUT" ] && [ ! done.log -nt "$OUT" ]; then
    note "nothing new since $OUT was built"
  else
    note "building $OUT"
    if [ "${BUILD_LOCAL:-0}" = 1 ]; then
      "$PY" "$SCRIPTS/build_subawards.py" build . stage "$OUT" --allow-empty
    else
      # The processor's efficiency cores, if it has them: cooler, and the fast cores stay free for the servers.
      small_cores=$(cat /sys/devices/cpu_atom/cpus 2>/dev/null)
      docker run --rm --init --label mcp-origin.job=usaspending-copy-subawards --user "$(id -u):$(id -g)" \
        --network none --memory "${MEMORY_CAP:-6g}" --memory-swap "${MEMORY_CAP:-6g}" --cpus 2 --cpu-shares 256 \
        ${small_cores:+--cpuset-cpus "$small_cores"} \
        -e TMPDIR=/sub/stage -v "$PWD:/sub" -v "$SCRIPTS:/scripts:ro" --entrypoint nice \
        "${IMAGE:-mcp-origin/usaspending-copy:live}" -n 15 ionice -c3 \
        python /scripts/build_subawards.py build /sub /sub/stage "/sub/$OUT" --allow-empty
    fi
    rc=$?
    if [ "$rc" != 0 ]; then note "ALERT build failed (exit $rc); the live file stays"; exit 6; fi
    note "built: $("$PY" -I "$SCRIPTS/build_subawards.py" prune . --stage stage)"
  fi
fi
if [ "$failed" -gt 0 ]; then note "$failed windows failed; run again to retry them"; exit 1; fi
note "all done"
