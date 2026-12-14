#!/usr/bin/env bash
# Reproduces EPMCDME-16829 locally: the old filesystem-policy test guard counted
# processes (/proc/<pid>), not threads, so it did not skip the three
# numpy-importing sandbox tests on a host where thread pressure exhausts
# RLIMIT_NPROC while the process count stays low. The current guard counts the
# user's threads and compares them with the host's soft RLIMIT_NPROC.
# Run from WSL (needs /proc, resource.RLIMIT_NPROC -- Linux only).
# Needs uv, or python3-venv, to build the one-time venv.
#
# Limit: the guard only sees threads in its own /proc. On a host with load it
# cannot see (for example a second WSL distro running as the same UID) the
# tests can still fail under a cap, and pytest itself may not start. Pass --cap
# explicitly, above that hidden load, in that case.
#
# Usage:
#   ./reproduce.sh --compare  # AC7 evidence: same cap on main's test file and on this branch's
#   ./reproduce.sh            # constrained run: tests SKIP (guard works) or FAIL (hidden load)
#   ./reproduce.sh --baseline # unconstrained run: expect the 3 tests to PASS
#   ./reproduce.sh --cap 150  # pick the RLIMIT_NPROC cap yourself
#
# --compare measures the user's threads (N), runs the three tests on the test file of
# $MAIN_REF (default origin/main, the old guard) and on this checkout (the new guard) with
# a cap near the thread count the guard sees in /proc (tries VISIBLE-4 .. VISIBLE+4, stepping by 1), and writes the raw outputs to
# $OUT_DIR (default /tmp): ac7-main-capped.txt and ac7-feature-capped.txt.
# Expected on a host that reproduces: main FAILS (BlockingIOError / pthread_create), this branch SKIPS.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd)"
TEST_REL="tests/codemie_tools/data_management/code_executor/test_filesystem_policy.py"
TEST_FILE="$REPO_ROOT/$TEST_REL"
VENV_DIR="$HOME/.cache/epmcdme-16829-repro-venv"
WORK_DIR="/tmp/epmcdme-16829-repro"
MAIN_REF="${MAIN_REF:-origin/main}"
OUT_DIR="${OUT_DIR:-/tmp}"
CAP=""
MODE="constrained"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --baseline) MODE="baseline"; shift ;;
    --compare) MODE="compare"; shift ;;
    --cap) CAP="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ ! -f "$TEST_FILE" ]]; then
  echo "Could not find $TEST_FILE -- is this script still under docs/superpowers/tasks/2026-11-18-epmcdme-16829/ in the repo checkout?" >&2
  exit 1
fi

if [[ ! -d "$VENV_DIR" ]]; then
  echo "Setting up a one-time venv at $VENV_DIR (numpy, matplotlib, openpyxl, pytest)..."
  if command -v uv >/dev/null 2>&1; then
    uv venv -q --python 3.12 "$VENV_DIR"
    uv pip install -q --python "$VENV_DIR/bin/python" numpy matplotlib openpyxl pytest
  elif python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/pip" install -q --upgrade pip
    "$VENV_DIR/bin/pip" install -q numpy matplotlib openpyxl pytest
  else
    echo "Need either uv or python3-venv (sudo apt install python3-venv); neither was found." >&2
    exit 1
  fi
fi

# Isolated from the repo's own tests/conftest.py and pytest.ini (they pull in
# the full codemie package and extra pytest plugins the 3 sandbox tests don't
# need). Copying the single test module elsewhere keeps pytest from climbing
# up into tests/ for config/conftest discovery.
FEATURE_DIR="$WORK_DIR/feature"
MAIN_DIR="$WORK_DIR/main"
mkdir -p "$FEATURE_DIR"
cp "$TEST_FILE" "$FEATURE_DIR/"

# Threads of the current user only. `ps -e` selects every process, so it must
# not be combined with -U (real UID, as RLIMIT_NPROC counts).
user_threads() {
  ps -L -U "$(id -un)" -o tid= | wc -l
}

# run_tests DIR [CAP]: with a cap, only the pytest process gets it (prlimit), not
# this shell, so the shell's own forks are not limited. Without prlimit, a subshell with ulimit.
run_tests() {
  local dir="$1"
  local cap="${2:-}"
  local -a cmd=("$VENV_DIR/bin/python" -m pytest test_filesystem_policy.py
    -k "test_guard_matplotlib_writes_single_and_multipage_pdf or test_guard_allows_matplotlib_png_generation or test_guard_allows_openpyxl_to_save_workbook"
    -v -rs --tb="${TB:-auto}")
  cd "$dir"
  if [[ -z "$cap" ]]; then
    PYTHONPATH="$REPO_ROOT/src" "${cmd[@]}"
  elif command -v prlimit >/dev/null 2>&1; then
    PYTHONPATH="$REPO_ROOT/src" prlimit --nproc="$cap:$cap" -- "${cmd[@]}"
  else
    (ulimit -u "$cap"; PYTHONPATH="$REPO_ROOT/src" "${cmd[@]}")
  fi
}

show_guard() {
  "$VENV_DIR/bin/python" -c '
import os
import resource
from pathlib import Path

uid = os.getuid()
threads = 0
for entry in Path("/proc").iterdir():
    if not entry.name.isdigit():
        continue
    try:
        status = (entry / "status").read_text().splitlines()
        real_uid = next(int(line.split()[1]) for line in status if line.startswith("Uid:"))
        if real_uid == uid:
            threads += sum(1 for _ in (entry / "task").iterdir())
    except (OSError, ValueError, StopIteration):
        continue
soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
skip = soft >= 0 and threads >= soft
print(f"user threads visible in /proc: {threads}; RLIMIT_NPROC soft={soft} hard={hard}; guard would skip: {skip}")
'
}

echo
echo "--- what the guard sees right now ---"
show_guard
echo

if [[ "$MODE" == "compare" ]]; then
  if ! git -C "$REPO_ROOT" cat-file -e "$MAIN_REF:$TEST_REL" 2>/dev/null; then
    echo "Could not read $TEST_REL from $MAIN_REF. Run 'git fetch origin' or set MAIN_REF=<ref>." >&2
    exit 1
  fi
  mkdir -p "$MAIN_DIR" "$OUT_DIR"
  git -C "$REPO_ROOT" show "$MAIN_REF:$TEST_REL" > "$MAIN_DIR/test_filesystem_policy.py"

  N=$(user_threads)
  SYSTEM_TASKS=$(ps -eLf | wc -l)
  VISIBLE=$(show_guard | sed -n 's/^user threads visible in \/proc: \([0-9]*\);.*/\1/p')
  OUT_MAIN="$OUT_DIR/ac7-main-capped.txt"
  OUT_FEATURE="$OUT_DIR/ac7-feature-capped.txt"
  echo "user threads (ps -L -U $(id -un)): $N; visible in /proc: $VISIBLE; whole machine (ps -eLf, with header): $SYSTEM_TASKS"
  echo "The guard compares the threads it sees in /proc with the cap, and the kernel may count more."
  echo "Caps from $((VISIBLE - 4)) to $((VISIBLE + 4)) are tried; the first one where main FAILS and the branch SKIPS is used."
  echo

  TB=line
  USED_CAP=""
  for STEP in -4 -3 -2 -1 0 1 2 3 4; do
    TRY_CAP=$((VISIBLE + STEP))
    if (( TRY_CAP < 1 )); then
      continue
    fi
    run_tests "$MAIN_DIR" "$TRY_CAP" > "$OUT_MAIN" 2>&1 || true
    run_tests "$FEATURE_DIR" "$TRY_CAP" > "$OUT_FEATURE" 2>&1 || true
    MAIN_FAILED=0
    FEATURE_SKIPPED=0
    grep -qE "^FAILED |[0-9]+ failed" "$OUT_MAIN" && MAIN_FAILED=1
    grep -qE "[0-9]+ skipped" "$OUT_FEATURE" && FEATURE_SKIPPED=1
    echo "cap=$TRY_CAP: main: $(tail -n 1 "$OUT_MAIN" | tr -d '=') | branch: $(tail -n 1 "$OUT_FEATURE" | tr -d '=')"
    USED_CAP="$TRY_CAP"
    if (( MAIN_FAILED && FEATURE_SKIPPED )); then
      break
    fi
    USED_CAP="$TRY_CAP (no cap gave main FAIL + branch SKIP; this is the last one tried)"
  done
  echo
  echo "=== main ($MAIN_REF, old guard), cap $USED_CAP ==="
  cat "$OUT_MAIN" 2>/dev/null || echo "(no run: every cap tried was below 1)"
  echo
  echo "=== this branch (new guard), cap $USED_CAP ==="
  cat "$OUT_FEATURE" 2>/dev/null || echo "(no run: every cap tried was below 1)"

  echo
  echo "################ AC7 summary (paste into the Jira ticket) ################"
  show_guard
  echo "cap used on both runs: $USED_CAP; user threads (ps -L -U): $N; visible in /proc: $VISIBLE; whole machine (ps -eLf): $SYSTEM_TASKS"
  echo
  echo "--- main ($MAIN_REF), old guard: result line and exact error text ---"
  tail -n 1 "$OUT_MAIN"
  grep -m 4 -E "BlockingIOError|pthread_create|Resource temporarily unavailable|returncode|OpenBLAS" "$OUT_MAIN" || echo "(no error text found: the tests did not fail on this host at this cap)"
  echo
  echo "--- this branch, new guard: result line and skip reason ---"
  tail -n 1 "$OUT_FEATURE"
  grep -m 1 "this user runs" "$OUT_FEATURE" || echo "(no skip: the guard did not skip at this cap)"
  echo
  echo "Raw outputs: $OUT_MAIN and $OUT_FEATURE"
  exit 0
fi

if [[ "$MODE" == "baseline" ]]; then
  echo "--- baseline run: host's real RLIMIT_NPROC soft limit, no artificial constraint ---"
  echo "Expected: all 3 tests PASS (matches CI)."
  echo
  run_tests "$FEATURE_DIR"
  exit $?
fi

echo "--- constrained run: simulating a thread/resource-constrained host ---"
echo "Expected: the 3 tests SKIP once the user's visible threads reach the cap."
echo "A FAILED result (EAGAIN / 'Resource temporarily unavailable', or an OpenBLAS"
echo "pthread_create error) means thread load the guard cannot see in its own /proc."
echo
echo "This host's ambient thread count drifts second to second, so the cap that"
echo "triggers the effect moves around too. If --cap was given explicitly, that single"
echo "value is used as-is; otherwise the script re-measures the user's threads and"
echo "tries a few margins around it."
echo

if [[ -n "$CAP" ]]; then
  CANDIDATES=("$CAP")
else
  CANDIDATES=()
  for OFFSET in -5 0 3 6 10 15 20 30; do
    AMBIENT=$(user_threads)
    CANDIDATES+=($((AMBIENT + OFFSET)))
  done
fi

for TRY_CAP in "${CANDIDATES[@]}"; do
  echo "=== trying RLIMIT_NPROC cap=$TRY_CAP ==="
  OUTPUT=$(run_tests "$FEATURE_DIR" "$TRY_CAP" 2>&1) || true
  echo "$OUTPUT"

  if ! grep -q "test session starts" <<<"$OUTPUT"; then
    echo "--> too tight: the test process itself could not even start. Trying a larger cap..."
    echo
    continue
  fi
  if grep -qE "^FAILED |[0-9]+ failed" <<<"$OUTPUT"; then
    echo
    echo "=== Failure at cap=$TRY_CAP that the guard did not skip (load outside this /proc, or the old guard). ==="
    exit 1
  fi
  if grep -qE "[0-9]+ skipped" <<<"$OUTPUT"; then
    echo
    echo "=== Guard worked: cap=$TRY_CAP made the guard skip the tests. ==="
    exit 0
  fi
  echo "--> too loose: all 3 tests passed. Trying a tighter cap..."
  echo
done

echo "None of the tried caps produced a failure or a skip this time (this host's ambient load"
echo "moved around too much during the run). Run the script again -- or pass an explicit"
echo "--cap close to what 'ps -L -U \$(id -un) -o tid= | wc -l' reports right now."
exit 2
