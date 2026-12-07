#!/bin/bash
# Run a command under /usr/bin/time -l and kill its whole process tree when the tree's physical
# footprint passes the limit (default 6 GB). Usage: guard.sh OUT ERR cmd...
#
# The metric is the physical footprint (`footprint -f bytes`), not RSS. Overrides for controls:
#   GUARD_LIMIT_BYTES  kill threshold in bytes (default 6000000000)
#   GUARD_METRIC_CMD   command run with the tree's pids as arguments, printing the tree's bytes
#   GUARD_PS_CMD       ps-compatible command, used to enumerate pid/ppid rows
out=$1; err=$2; shift 2
limit=${GUARD_LIMIT_BYTES:-6000000000}
enumerator=${GUARD_PS_CMD:-ps}
# Job control puts the timed job in its own process group, so terminate_tree can kill the group. Where the sandbox
# refuses setpgid, bash prints "child setpgid (...): Operation not permitted" and the job stays in this script's
# group; the group kill then finds nothing and the per-PID kill of the last snapshot does the work (checked
# 2026-12-06: a 300 MB limit killed a growing process at 307 MB within a second).
set -m

# Do not start the command at all when the system process listing is unavailable.
if ! ps -axo pid=,ppid= >/dev/null 2>&1; then
  echo "ABORTED: system process-tree enumeration unavailable before launch; command not started" >> "$err"
  exit 1
fi

footprint_of_pids() {
  local output pid sample total=0
  local args=() live=() p state
  # A zombie (Z) or exiting (E) process passes `kill -0` but `footprint` cannot read it, and one such PID
  # fails the whole call (exit 66). It holds no memory to measure, so treat it as already exited.
  for p in "$@"; do
    state=$(ps -o stat= -p "$p" 2>/dev/null)
    case "$state" in Z*|E*) continue ;; esac
    live+=("$p")
  done
  [ "${#live[@]}" -gt 0 ] || return 1
  set -- "${live[@]}"
  for p in "$@"; do args+=(-p "$p"); done
  output=$(footprint -f bytes "${args[@]}" 2>/dev/null) || return 1
  for pid in "$@"; do
    sample=$(printf '%s\n' "$output" | awk -v wanted="$pid" '
      /\[[0-9]+\].*: 64-bit +Footprint: / {
        header=$0; sub(/^.*\[/,"",header); sub(/\].*$/,"",header)
        if (header == wanted) { for (i=1;i<=NF;i++) if ($i=="Footprint:") print $(i+1) }
      }
    ')
    if [ -z "$sample" ]; then
      # A PID that exited between ps and footprint is an egress race; a live PID
      # missing from footprint output is an unmeasurable process and fails closed.
      kill -0 "$pid" 2>/dev/null && return 1
      continue
    fi
    case "$sample" in ''|*[!0-9]*) return 1 ;; esac
    total=$((total + sample))
  done
  [ "$total" -gt 0 ] || return 1
  printf '%s\n' "$total"
}

tree_from_snapshot() {
  awk -v root="$tp" '
    { ppid[$1]=$2; pids[n++]=$1 }
    END {
      inTree[root]=1; changed=1
      while (changed) {
        changed=0
        for (i=0;i<n;i++) { p=pids[i]; if (!(p in inTree) && (ppid[p] in inTree)) { inTree[p]=1; changed=1 } }
      }
      for (p in inTree) printf "%s ", p
    }
  ' <<< "$1"
}

tree_is_quiescent() {
  local snapshot tree p state root_state
  # Treat only native footprint failures as candidate egress. Recheck with the
  # system listing rather than an injected enumerator, so partial control output
  # cannot hide a live process.
  snapshot=$(ps -axo pid=,ppid=,pgid=,stat= 2>/dev/null) || return 1
  printf '%s\n' "$snapshot" | awk '$1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ && $3 ~ /^[0-9]+$/ && $4 ~ /^[A-Za-z]/ { rows++ } END { exit rows ? 0 : 1 }' || return 1
  tree=$(tree_from_snapshot "$snapshot")
  root_state=$(printf '%s\n' "$snapshot" | awk -v root="$tp" '$1==root { print $4; exit }')
  case "$root_state" in
    ''|Z*|X*) ;;
    *) return 1 ;;
  esac

  # A process known from either snapshot must have exited. Also check the
  # original process group for work that is no longer a PPID descendant.
  for p in $last_tree $tree; do
    state=$(printf '%s\n' "$snapshot" | awk -v wanted="$p" '$1==wanted { print $4; exit }')
    case "$state" in
      ''|Z*|X*) ;;
      *) return 1 ;;
    esac
  done
  ! printf '%s\n' "$snapshot" | awk -v group="$tp" '$3==group && $4 !~ /^[ZX]/ { live=1 } END { exit live ? 0 : 1 }'
}

# True when the timed wrapper (the /usr/bin/time child, the root of the tree) has exited: gone from ps, or a
# zombie/exited entry waiting for the common `wait` below.
root_exited() {
  local state
  state=$(ps -o stat= -p "$tp" 2>/dev/null)
  case "$state" in ''|Z*|X*) return 0 ;; *) return 1 ;; esac
}

# The workload can end between the tree snapshot and the footprint call, leaving the wrapper alive for a few
# milliseconds while it prints its resource block. Give a wrapper that is already exiting up to 1 s to finish;
# a wrapper that stays alive with an unmeasurable tree is not an egress race and the caller aborts.
wait_for_root_exit() {
  local i
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    root_exited && return 0
    sleep 0.05
  done
  return 1
}

terminate_tree() {
  local tree="$1" p
  # Terminate the timed job's process group first, then known PIDs in case any child
  # changed groups after the last complete snapshot.
  kill -9 -- -"$tp" 2>/dev/null
  [ -n "$tree" ] || tree=$tp
  for p in $tree; do kill -9 "$p" 2>/dev/null; done
}

/usr/bin/time -l "$@" > "$out" 2> "$err" &
tp=$!
peak=0; polls=0; observations=0; failure=0; last_tree="$tp"
while :; do
  # A process can exit between the liveness check and ps. That egress race is normal.
  kill -0 "$tp" 2>/dev/null || break
  if ! snapshot=$($enumerator -axo pid=,ppid= 2>/dev/null); then
    if ! kill -0 "$tp" 2>/dev/null; then break; fi
    failure=1
    echo "ABORTED: process-tree enumeration failed while pid $tp was live" >> "$err"
    # Monitor mode gives the timed wrapper a process group; terminate that group
    # even when the live process tree cannot be enumerated.
    terminate_tree "$last_tree"
    break
  fi
  if ! printf '%s\n' "$snapshot" | awk -v root="$tp" '$1==root { found=1 } END { exit !found }'; then
    if ! kill -0 "$tp" 2>/dev/null; then break; fi
    failure=1
    echo "ABORTED: process-tree enumeration omitted live wrapper pid $tp" >> "$err"
    terminate_tree "$last_tree"
    break
  fi
  tree=$(tree_from_snapshot "$snapshot")
  last_tree="$tree"
  polls=$((polls+1))
  native_metric=1
  if [ -n "${GUARD_METRIC_CMD:-}" ]; then
    native_metric=0
    total=$($GUARD_METRIC_CMD $tree 2>/dev/null)
    metric_status=$?
  else
    total=$(footprint_of_pids $tree)
    metric_status=$?
  fi
  case "$total" in
    ''|*[!0-9]*) metric_status=1 ;;
  esac
  [ "$total" != 0 ] || metric_status=1
  if [ "$metric_status" -ne 0 ]; then
    if [ "$native_metric" -eq 1 ] && { root_exited || tree_is_quiescent || wait_for_root_exit; }; then
      # The timed wrapper has exited (or its exit raced the poll) and with it the workload. The common wait below reaps
      # the wrapper and preserves the command's actual exit status. The final
      # diagnostic still records zero samples when no measurement succeeded.
      break
    fi
    failure=1
    echo "ABORTED: process-tree metric unreadable (got '${total:-<empty>}'); a guard that cannot measure must not run" >> "$err"
    terminate_tree "$tree"
    break
  fi
  observations=$((observations+1))
  if [ "$total" -gt "$peak" ]; then peak=$total; fi
  if [ "$total" -gt "$limit" ]; then
    echo "ABORTED: process-tree footprint ${total} bytes > ${limit} bytes" >> "$err"
    terminate_tree "$tree"
    failure=1
    break
  fi
  sleep 0.2
done
wait "$tp"
child_status=$?
if [ "$observations" -eq 0 ]; then
  # A zero here would be a fabricated measurement: no valid footprint was observed.
  echo "GUARD: polls=$polls observed_samples=0 limit_bytes=$limit" >> "$err"
else
  echo "GUARD: polls=$polls observed_samples=$observations max_tree_footprint_bytes=$peak limit_bytes=$limit" >> "$err"
fi
[ "$failure" -eq 0 ] || exit 1
exit "$child_status"
