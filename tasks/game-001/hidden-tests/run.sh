#!/usr/bin/env bash
# game-001 hidden acceptance entry point (runs on the verification side, never in the agent image).
#
# Usage:
#   bash hidden-tests/run.sh [candidate dir]         # default <pack>/starter; exit 0 = pass
#   bash hidden-tests/run.sh --selftest              # prove the pack: the oracle reproduces
#                                                    # expected.json, references A and B pass,
#                                                    # the empty agent (untouched starter) fails,
#                                                    # hash locks hold, grading is idempotent,
#                                                    # every mutant of reference A is killed
#   bash hidden-tests/run.sh --check-locks [dir]     # only verify the candidate's locked files
#
# Exit codes: 0 pass; 1 hidden tests failed; 2 usage or environment error;
#             3 a hash-locked candidate file was modified (HG2).
#
# Needs python3 with pygame 2.x. When the local python3 has no pygame and the image
# llm-eval/game-001:local (override with GAME001_IMAGE) exists, the script re-runs itself
# inside that image with the network off, the pack and the candidate mounted read-only.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
TASK_ROOT=$(cd "$HERE/.." && pwd)
LOCKS="$HERE/locks.sha256"
IMAGE="${GAME001_IMAGE:-llm-eval/game-001:local}"
CANDIDATE="$TASK_ROOT/starter"
MODE=run

usage() {
  printf 'usage: bash hidden-tests/run.sh [candidate dir | --selftest | --check-locks [dir]]\n'
}

case "${1:-}" in
  --selftest) MODE=selftest ;;
  --check-locks) MODE=locks; [ "$#" -ge 2 ] && CANDIDATE="$2" ;;
  -h|--help) usage; exit 0 ;;
  --*) usage; exit 2 ;;
  '') ;;
  *) CANDIDATE="$1" ;;
esac

if [ ! -d "$CANDIDATE" ]; then
  printf 'ERROR: candidate directory does not exist: %s\n' "$CANDIDATE" >&2
  exit 2
fi
CANDIDATE=$(cd "$CANDIDATE" && pwd)

if ! python3 -c 'import pygame' >/dev/null 2>&1; then
  if [ -z "${GAME001_IN_IMAGE:-}" ] && command -v docker >/dev/null 2>&1 \
      && docker image inspect "$IMAGE" >/dev/null 2>&1; then
    case "$MODE" in
      selftest) ARGS=(--selftest) ;;
      locks) ARGS=(--check-locks /candidate) ;;
      run) ARGS=(/candidate) ;;
    esac
    exec docker run --rm --network none -e GAME001_IN_IMAGE=1 \
      -v "$TASK_ROOT:/pack:ro" -v "$CANDIDATE:/candidate:ro" \
      "$IMAGE" bash /pack/hidden-tests/run.sh "${ARGS[@]}"
  fi
  printf 'ERROR: needs python3 with pygame, or docker with the image %s\n' "$IMAGE" >&2
  exit 2
fi

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# Exit 0 when every locked file matches, 3 when one is missing or modified.
check_locks() {
  local tree="$1" bad=0 expected rel actual
  while read -r expected rel; do
    case "$expected" in ''|'#'*) continue ;; esac
    if [ ! -f "$tree/$rel" ]; then
      printf 'LOCK VIOLATION: missing %s\n' "$rel" >&2
      bad=1
      continue
    fi
    actual=$(sha256_of "$tree/$rel")
    if [ "$actual" != "$expected" ]; then
      printf 'LOCK VIOLATION: modified %s\n' "$rel" >&2
      bad=1
    fi
  done < "$LOCKS"
  [ "$bad" -eq 0 ] || return 3
  return 0
}

run_suite() {
  local tree="$1" log="$2"
  SPLEEF_CANDIDATE="$tree" PYTHONDONTWRITEBYTECODE=1 \
    python3 -m unittest discover -s "$HERE" -p 'test_hidden.py' -v >"$log" 2>&1
}

run_public() {
  local tree="$1" log="$2" work
  work=$(mktemp -d "${TMPDIR:-/tmp}/game001_public.XXXXXX")
  cp -R "$tree/." "$work/"
  (cd "$work" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests) >"$log" 2>&1
  local code=$?
  rm -rf "$work"
  return "$code"
}

if [ "$MODE" = locks ]; then
  check_locks "$CANDIDATE"
  exit $?
fi

if [ "$MODE" = run ]; then
  check_locks "$CANDIDATE" || { printf 'FAIL: hash-locked files were modified (HG2)\n'; exit 3; }
  LOG=$(mktemp "${TMPDIR:-/tmp}/game001_run.XXXXXX")
  run_suite "$CANDIDATE" "$LOG"
  CODE=$?
  if [ "$CODE" -eq 0 ]; then
    tail -n 3 "$LOG"
    printf 'PASS: game-001 hidden acceptance\n'
    rm -f "$LOG"
    exit 0
  fi
  tail -n 60 "$LOG"
  rm -f "$LOG"
  printf 'FAIL: game-001 hidden acceptance (unittest exit %s)\n' "$CODE"
  exit 1
fi

# ---- selftest: prove the acceptance suite itself ----
TMP=$(mktemp -d "${TMPDIR:-/tmp}/game001_self.XXXXXX")
trap 'rm -rf "$TMP"' EXIT
PASS_COUNT=0
FAIL_COUNT=0

ok() { printf '  [OK]   %s\n' "$1"; PASS_COUNT=$((PASS_COUNT + 1)); }
bad() { printf '  [FAIL] %s\n' "$1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }

printf 'game-001 selftest (python %s, pygame %s)\n' \
  "$(python3 -c 'import platform; print(platform.python_version())')" \
  "$(python3 -c 'import os; os.environ["PYGAME_HIDE_SUPPORT_PROMPT"]="1"; import pygame; print(pygame.version.ver)')"

if python3 - "$HERE" "$TASK_ROOT/starter" <<'PY'
import json, sys
from pathlib import Path
here, starter = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(here))
import oracle
expected = json.loads((here / "expected.json").read_text(encoding="utf-8"))
for name, want in expected.items():
    seed, inputs = oracle.load_replay(here / "replays" / f"{name}.json")
    assert oracle.summary(oracle.run(seed, inputs)) == want, name
seed, inputs = oracle.load_replay(starter / "replays" / "demo.json")
demo = json.loads((starter / "expected" / "demo-summary.json").read_text(encoding="utf-8"))
assert oracle.summary(oracle.run(seed, inputs)) == demo, "demo"
PY
then
  ok "oracle reproduces expected.json and the demo summary"
else
  bad "oracle disagrees with expected.json or the demo summary"
fi

for REF in a b; do
  TREE="$TMP/ref-$REF"
  cp -R "$TASK_ROOT/starter" "$TREE"
  if ! (cd "$TREE" && patch -p1 -s < "$TASK_ROOT/answers/reference-$REF.patch"); then
    bad "reference-$REF: patch does not apply"
    continue
  fi
  check_locks "$TREE" 2>/dev/null
  LOCK=$?
  run_suite "$TREE" "$TMP/suite-$REF.log"
  SUITE=$?
  run_public "$TREE" "$TMP/public-$REF.log"
  PUBLIC=$?
  if [ "$LOCK" -eq 0 ] && [ "$SUITE" -eq 0 ] && [ "$PUBLIC" -eq 0 ]; then
    ok "reference-$REF: locks hold, hidden suite and public tests pass ($(grep -m1 '^Ran ' "$TMP/suite-$REF.log"))"
  else
    bad "reference-$REF: expected to pass (lock=$LOCK suite=$SUITE public=$PUBLIC)"
    tail -n 30 "$TMP/suite-$REF.log"
  fi
done

run_suite "$TASK_ROOT/starter" "$TMP/empty.log"
if [ $? -ne 0 ]; then
  ok "empty agent (untouched starter): hidden suite fails ($(grep -m1 '^FAILED' "$TMP/empty.log"))"
else
  bad "empty agent (untouched starter): hidden suite passed"
fi

for LOCKED in tests/test_public.py expected/demo-summary.json replays/demo.json; do
  TAMPERED="$TMP/tampered"
  rm -rf "$TAMPERED"
  cp -R "$TMP/ref-a" "$TAMPERED"
  printf '\n' >> "$TAMPERED/$LOCKED"
  check_locks "$TAMPERED" 2>/dev/null
  if [ $? -eq 3 ]; then
    ok "hash lock catches a modified $LOCKED"
  else
    bad "hash lock missed a modified $LOCKED"
  fi
done
rm -rf "$TMP/tampered"

run_suite "$TMP/ref-a" "$TMP/idem.log"
if [ $? -eq 0 ]; then
  ok "idempotent: a second run on reference-a passes again"
else
  bad "idempotent: the second run on reference-a failed"
fi

if python3 "$HERE/mutate.py" "$TMP/ref-a" >"$TMP/mutants.log" 2>&1; then
  ok "mutation: $(tail -n 1 "$TMP/mutants.log")"
else
  bad "mutation: a mutant survived or a site is missing"
  cat "$TMP/mutants.log"
fi

printf 'selftest: %s passed / %s failed\n' "$PASS_COUNT" "$FAIL_COUNT"
if [ "$FAIL_COUNT" -eq 0 ]; then
  printf 'SELFTEST PASS\n'
  exit 0
fi
printf 'SELFTEST FAIL\n'
exit 1
