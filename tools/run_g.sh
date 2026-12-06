#!/bin/bash
# run_g.sh RUN_DIR  -- run from the repo root.
# Checks (G): the cleaner, run end to end on tablea2.csv under tools/guard.sh, still produces
#   byte-identical outputs to the baseline, and stays within the memory target (MEM).
# G passes only when RUN_DIR/guard_exit.txt is exactly "exit=0" AND the sha256 column of
#   RUN_DIR/hashes.txt (5 lines: cleaned csv, verify_log, possible_typos, cleaning_summary,
#   prefilter) equals the first column of ${G_BASELINE} (also 5 lines).
# MEM passes when the integer on the "peak memory footprint" line of RUN_DIR/guard.err is
#   <= ${MEM_TARGET:-2514164092}; missing or non-integer fails.
# H passes when tools/check_edge_cases.py finds every edge case of data-cleanup/reference/edge_cases.json holding in
#   the run (rule 4). UN1 passes when the run's out/edge_decision_matrix.csv equals docs/data/edge_decision_matrix.csv
#   byte for byte: the committed CSV is the one the script writes from edge_cases.json.
# Exit 0 only when G, MEM, H and UN1 all pass; 1 otherwise; 2 if RUN_DIR already exists.
# On G pass, RUN_DIR/*.csv and RUN_DIR/out/*.csv are deleted unless G_KEEP=1.
# Env: G_BASELINE, MEM_TARGET, G_KEEP.
run=$1
if [ -z "$run" ]; then echo "usage: tools/run_g.sh RUN_DIR" >&2; exit 2; fi
if [ -e "$run" ]; then echo "ERROR: $run already exists" >&2; exit 2; fi
baseline=${G_BASELINE:-archive/evidence-2026-12-06-edge-cases/G/hashes.txt}
target=${MEM_TARGET:-2514164092}
mkdir -p "$run" || exit 2
shasum -a 256 data-cleanup/tablea2_parsefilter_repair.py tablea2.csv data-cleanup/reference/*.json > "$run/inputs_sha.txt"
tools/guard.sh "$run/guard.out" "$run/guard.err" python3 -E -P data-cleanup/tablea2_parsefilter_repair.py --output "$run/out" --verify-log "$run/verify_log.csv" --dump-prefilter "$run/prefilter.csv"
echo "exit=$?" > "$run/guard_exit.txt"
( cd "$run" && shasum -a 256 out/tablea2_cleaned_parsefilter_repair.csv verify_log.csv out/possible_typos.csv out/cleaning_summary.csv prefilter.csv > hashes.txt )
h=H_FAIL
python3 -E -P tools/check_edge_cases.py "$run/verify_log.csv" > "$run/h.txt" 2>&1 && h=H_PASS
u=UN1_FAIL
cmp -s "$run/out/edge_decision_matrix.csv" docs/data/edge_decision_matrix.csv && u=UN1_PASS

g=G_FAIL
if [ "$(cat "$run/guard_exit.txt")" = "exit=0" ] && [ -f "$baseline" ] \
   && [ "$(wc -l < "$run/hashes.txt" | tr -d ' ')" = 5 ] \
   && [ "$(wc -l < "$baseline" | tr -d ' ')" = 5 ] \
   && [ "$(awk '{print $1}' "$run/hashes.txt")" = "$(awk '{print $1}' "$baseline")" ]; then
  g=G_PASS
fi

mem=$(awk '/peak memory footprint$/ {print $1; exit}' "$run/guard.err" 2>/dev/null)
m=MEM_FAIL
case "$mem" in
  ''|*[!0-9]*) mem=missing ;;
  *) [ "$mem" -le "$target" ] && m=MEM_PASS ;;
esac

echo "$g"
echo "$m $mem"
echo "$h $(head -1 "$run/h.txt")"
echo "$u"
if [ "$g" = G_PASS ] && [ "$h" = H_PASS ] && [ "$u" = UN1_PASS ] && [ "${G_KEEP:-0}" != 1 ]; then
  rm -f "$run"/*.csv "$run"/out/*.csv
fi
[ "$g" = G_PASS ] && [ "$m" = MEM_PASS ] && [ "$h" = H_PASS ] && [ "$u" = UN1_PASS ]
