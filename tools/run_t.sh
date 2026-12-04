#!/bin/bash
# run_t.sh RUN_DIR  -- run from the repo root.
# Checks (T): the unittest suite fails on exactly the same tests as the baseline.
# T passes (T_PASS, exit 0) only when RUN_DIR/failing_ids.txt (sorted ERROR:/FAIL: lines of
#   t.err) has no diff against ${T_BASELINE} AND t.err contains a line starting "Ran "
#   (the suite actually ran). Otherwise T_FAIL, exit 1. Exit 2 if RUN_DIR already exists.
#   The suite's summary counts (ran/failures/errors/skipped/expected_failures/unexpected_successes,
#   from the "Ran N tests" line and the final OK/FAILED line of t.err) are written to
#   RUN_DIR/summary.txt and must also have no diff against
#   ${T_SUMMARY_BASELINE:-$(dirname "$T_BASELINE_PATH")/summary.txt}.
# Env: T_BASELINE, T_SUMMARY_BASELINE.
# summarize T_ERR: print the six counts, fixed order, key=value; a count absent from the line is 0.
#SUMMARY_FN_BEGIN
summarize() {
  awk '
    /^Ran [0-9]+ tests? in / { ran=$2 }
    /^(OK|FAILED)( \(|$)/ {
      line=$0
      n=split(line, parts, /[(,)]/)
      for (i=1;i<=n;i++) {
        item=parts[i]; sub(/^ +/, "", item)
        if (match(item, /^[a-z ]+=[0-9]+$/)) {
          split(item, kv, "="); c[kv[1]]=kv[2]
        }
      }
    }
    END {
      printf "ran=%d\nfailures=%d\nerrors=%d\nskipped=%d\nexpected_failures=%d\nunexpected_successes=%d\n", ran, c["failures"], c["errors"], c["skipped"], c["expected failures"], c["unexpected successes"]
    }' "$1"
}
#SUMMARY_FN_END
run=$1
if [ -z "$run" ]; then echo "usage: tools/run_t.sh RUN_DIR" >&2; exit 2; fi
if [ -e "$run" ]; then echo "ERROR: $run already exists" >&2; exit 2; fi
baseline=${T_BASELINE:-archive/evidence-2026-12-04-columnar/baseline/T4/failing_ids.txt}
summary_baseline=${T_SUMMARY_BASELINE:-$(dirname "$baseline")/summary.txt}
mkdir -p "$run" || exit 2
shasum -a 256 data-cleanup/tablea2_parsefilter_repair.py > "$run/script_sha.txt"
tools/guard.sh "$run/t.out" "$run/t.err" python3 -I -m unittest discover -s tests
echo "exit=$?" > "$run/t_exit.txt"
/usr/bin/grep -E '^(ERROR|FAIL):' "$run/t.err" | sort > "$run/failing_ids.txt"

if ! /usr/bin/grep -q '^Ran ' "$run/t.err"; then
  echo T_FAIL
  echo "t.err has no 'Ran ' line: the suite did not run"
  exit 1
fi
summarize "$run/t.err" > "$run/summary.txt"
ok=1
diff "$baseline" "$run/failing_ids.txt" || ok=0
diff "$summary_baseline" "$run/summary.txt" || ok=0
if [ "$ok" = 1 ]; then
  echo T_PASS
  exit 0
fi
echo T_FAIL
exit 1
