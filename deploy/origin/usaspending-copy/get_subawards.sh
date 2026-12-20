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
set -u
DIR=${1:?usage: get_subawards.sh DIR}
cd "$DIR" || exit 1
mkdir -p zips
UA="1102tools-audit/1"
API=${USASPENDING_API:-https://api.usaspending.gov}
GAP=${GAP:-3}
[ "$GAP" -ge 2 ] 2>/dev/null || GAP=2
WINDOW=${WINDOW:-quarter}
PAUSE=${PAUSE_FILE:-/run/usaspending-pause}
TODAY=${TODAY:-$(date -u +%F)}
last=0
failed=0

busy() {
  [ -e "$PAUSE" ] && return 0
  for u in usaspending-copy-sync usaspending-copy-compare usaspending-copy-filec usaspending-ref-toptier usaspending-ref-cfda usaspending-ref-glossary; do
    case "$(systemctl show -p ActiveState --value "$u" 2>/dev/null)" in active|activating|reloading) return 0;; esac
  done
  return 1
}
note() { echo "$(date +%T) $*" >> run.log; }
jget() { python3 -c "import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    sys.exit(1)
print($1)"; }
# pace: wait for other jobs, then until GAP seconds have passed since the last request.
pace() {
  while busy; do sleep 60; done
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
  if [ "$rows" = "0" ]; then echo "empty $label" >> done.log; note "$label empty"; return 0; fi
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
if [ "${TAIL:-0}" = 1 ]; then
  read -r ts te < <(tail_window)
  label="TAIL${ts}_${te}_${TODAY}"
  done_already "$label" || fetch "$label" "$ts" "$te" || failed=$((failed+1))
fi
if [ "$failed" -gt 0 ]; then note "$failed windows failed; run again to retry them"; exit 1; fi
note "all done"
