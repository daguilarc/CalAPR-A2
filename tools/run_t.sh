#!/bin/bash
# run_t.sh RUN_DIR  -- run from the repo root.
# Checks (T): the unittest suite runs and passes. T passes (T_PASS, exit 0) only when unittest exits 0 (no failure,
#   error or unexpected success, and at least one test ran), its summary counts failures=0 and errors=0, no test is
#   skipped, and every tests/test*.py file ran at least one test (a file
#   discovery missed, or one with no TestCase, fails T). Otherwise T_FAIL, exit 1.
#   Exit 2 if RUN_DIR already exists. The six summary counts are written to RUN_DIR/summary.txt.
#   (Until 2026-12-05 T passed when the suite failed on the same tests as a baseline; its last baseline held 60
#   failing tests.) The suite runs under python3 -E -P, not -I: on this machine pandera's typing_extensions is in the
#   user site, which -I hides; -E -P still keeps environment variables and the working directory off the path.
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
mkdir -p "$run" || exit 2
shasum -a 256 data-cleanup/tablea2_parsefilter_repair.py > "$run/script_sha.txt"
tools/guard.sh "$run/t.out" "$run/t.err" python3 -E -P -m unittest discover -v -s tests
status=$?
echo "exit=$status" > "$run/t_exit.txt"
/usr/bin/grep -E '^(ERROR|FAIL):' "$run/t.err" | sort > "$run/failing_ids.txt"

if ! /usr/bin/grep -q '^Ran ' "$run/t.err"; then
  echo T_FAIL
  echo "t.err has no 'Ran ' line: the suite did not run"
  exit 1
fi
summarize "$run/t.err" > "$run/summary.txt"
/usr/bin/grep -E " \.\.\. skipped " "$run/t.err" > "$run/unexpected_skips.txt"
# a verbose result line starts "test_name (module.Class.test_name)"; with a docstring its outcome is on the next line
/usr/bin/sed -nE 's/^[A-Za-z0-9_]+ \(([A-Za-z0-9_]+)\.[A-Za-z0-9_.]+\)( |$).*/\1/p' "$run/t.err" | sort -u > "$run/modules_ran.txt"
ls tests/test*.py | /usr/bin/sed -E 's#^tests/(.*)\.py$#\1#' | sort | comm -23 - "$run/modules_ran.txt" > "$run/modules_not_run.txt"
if [ "$status" -eq 0 ] && /usr/bin/grep -qx 'failures=0' "$run/summary.txt" && /usr/bin/grep -qx 'errors=0' "$run/summary.txt" \
   && ! /usr/bin/grep -qx 'ran=0' "$run/summary.txt" && [ ! -s "$run/unexpected_skips.txt" ] \
   && [ ! -s "$run/modules_not_run.txt" ]; then
  echo T_PASS
  exit 0
fi
cat "$run/failing_ids.txt" "$run/unexpected_skips.txt"
sed 's/^/no test ran from tests\//' "$run/modules_not_run.txt"
echo "unittest exit=$status"
echo T_FAIL
exit 1
