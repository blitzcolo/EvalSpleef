#!/usr/bin/env bash
# rust-001 hidden acceptance entry point (runs on the verification side, never in the agent image).
#
# Usage:
#   bash hidden-tests/run.sh [candidate dir]   # default <pack>/starter; exit 0 = pass
#   bash hidden-tests/run.sh --selftest        # prove the pack: references A and B pass,
#                                              # the empty agent (untouched starter) fails,
#                                              # the hash lock catches tampering, grading is idempotent
#   bash hidden-tests/run.sh --check-locks     # only verify the candidate's hash-locked files
#
# Exit codes: 0 pass; 1 hidden tests or CLI check failed; 2 usage or environment error;
#             3 a hash-locked candidate file was modified (HG2).
#
# Needs cargo with the crates of starter/Cargo.lock in the local registry cache (the
# llm-eval/rust-001 image pre-fetches them and sets CARGO_NET_OFFLINE=true).
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
TASK_ROOT=$(cd "$HERE/.." && pwd)
LOCKS="$HERE/locks.sha256"
FIXTURES="$HERE/fixtures"
CANDIDATE="$TASK_ROOT/starter"
SELFTEST=0
LOCKS_ONLY=0

usage() {
  printf 'usage: bash hidden-tests/run.sh [candidate dir | --selftest | --check-locks]\n'
}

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

# Copy a candidate into a scratch tree with the hidden tests added under tests/.
stage() {
  local tree="$1" work="$2"
  mkdir -p "$work"
  (cd "$tree" && tar --exclude=./target -cf - .) | (cd "$work" && tar -xf -)
  mkdir -p "$work/tests"
  cp -R "$HERE/tests/." "$work/tests/"
}

# Compare jobrun stdout with the expected file line by line; expected lines are bash globs.
match_lines() {
  local actual="$1" expected="$2" a e
  [ "$(wc -l < "$actual")" -eq "$(wc -l < "$expected")" ] || return 1
  while IFS= read -r e <&3 && IFS= read -r a <&4; do
    case "$a" in
      $e) ;;
      *) printf 'stdout line %q does not match %q\n' "$a" "$e"; return 1 ;;
    esac
  done 3<"$expected" 4<"$actual"
  return 0
}

# Black-box check of the built binary: stdout, exit codes, log files, usage errors.
cli_check() {
  local bin="$1" scratch="$2" code
  mkdir -p "$scratch/run"
  cp "$FIXTURES/e2e.jobs" "$FIXTURES/greet.sh" "$FIXTURES/exit5.sh" "$scratch/run/"
  (cd "$scratch/run" && "$bin" -j 2 --timeout-ms 1500 --log-dir logs e2e.jobs \
    >"$scratch/out.txt" 2>"$scratch/err.txt" </dev/null)
  code=$?
  if [ "$code" -ne 1 ]; then
    printf 'CLI: expected exit 1 for the mixed fixture, got %s\n' "$code"
    return 1
  fi
  match_lines "$scratch/out.txt" "$FIXTURES/e2e.expected" || { cat "$scratch/out.txt"; return 1; }
  [ "$(cat "$scratch/run/logs/greet.out")" = "hello from greet" ] || { printf 'CLI: logs/greet.out wrong\n'; return 1; }
  [ "$(cat "$scratch/run/logs/greet.err")" = "greet warning" ] || { printf 'CLI: logs/greet.err wrong\n'; return 1; }
  (cd "$scratch/run" && "$bin" -j 0 e2e.jobs >"$scratch/usage.txt" 2>/dev/null </dev/null)
  code=$?
  if [ "$code" -ne 2 ] || [ -s "$scratch/usage.txt" ]; then
    printf 'CLI: -j 0 must exit 2 with empty stdout (got %s)\n' "$code"
    return 1
  fi
  return 0
}

# Run cargo test with the hidden tests, then the black-box CLI check.
# Returns 0 pass, 1 test or CLI failure, 2 when the candidate cannot be staged.
run_suite() {
  local tree="$1" scratch="$2" log="$3"
  stage "$tree" "$scratch/work" || return 2
  # A private target dir per staged tree: cargo decides freshness by mtime and the root
  # package's artifact names do not depend on its path, so a shared target dir can hand
  # one candidate's stale binary to another.
  local target="$scratch/work/target"
  (cd "$scratch/work" && CARGO_TARGET_DIR="$target" cargo test --locked --quiet) >"$log" 2>&1 || return 1
  cli_check "$target/debug/jobrun" "$scratch/cli" >>"$log" 2>&1 || return 1
  return 0
}

if [ "$#" -ge 1 ]; then
  case "$1" in
    --selftest) SELFTEST=1 ;;
    --check-locks) LOCKS_ONLY=1 ;;
    -h|--help) usage; exit 0 ;;
    --*) usage; exit 2 ;;
    *) CANDIDATE="$1" ;;
  esac
fi

if ! command -v cargo >/dev/null 2>&1; then
  printf 'ERROR: cargo not found on PATH\n' >&2
  exit 2
fi
if [ ! -d "$CANDIDATE" ]; then
  printf 'ERROR: candidate directory does not exist: %s\n' "$CANDIDATE" >&2
  exit 2
fi

if [ "$LOCKS_ONLY" -eq 1 ]; then
  check_locks "$CANDIDATE" || { printf 'FAIL: hash-locked files were modified (HG2)\n'; exit 3; }
  printf 'PASS: rust-001 hash-locked files are unchanged\n'
  exit 0
fi

if [ "$SELFTEST" -eq 0 ]; then
  check_locks "$CANDIDATE" || { printf 'FAIL: hash-locked files were modified (HG2)\n'; exit 3; }
  SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/rust001_run.XXXXXX")
  trap 'rm -rf "$SCRATCH"' EXIT
  run_suite "$CANDIDATE" "$SCRATCH" "$SCRATCH/log.txt"
  CODE=$?
  if [ "$CODE" -eq 0 ]; then
    printf 'PASS: rust-001 hidden cargo tests and CLI check passed\n'
    exit 0
  fi
  tail -n 40 "$SCRATCH/log.txt"
  printf 'FAIL: rust-001 hidden acceptance failed (code %s)\n' "$CODE"
  exit 1
fi

# ---- selftest ----
TMP=$(mktemp -d "${TMPDIR:-/tmp}/rust001_self.XXXXXX")
trap 'rm -rf "$TMP"' EXIT
PASS_COUNT=0
FAIL_COUNT=0

ok() { printf '  [OK]   %s\n' "$1"; PASS_COUNT=$((PASS_COUNT + 1)); }
bad() { printf '  [FAIL] %s\n' "$1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }

expect_pass() {
  local label="$1" tree="$2" n="$3"
  check_locks "$tree" 2>/dev/null
  local lock_code=$?
  run_suite "$tree" "$TMP/s$n" "$TMP/log$n.txt"
  local code=$?
  if [ "$lock_code" -eq 0 ] && [ "$code" -eq 0 ]; then
    ok "$label: locks hold and hidden tests pass (expected pass)"
  else
    bad "$label: expected pass (lock=$lock_code suite=$code)"
    tail -n 30 "$TMP/log$n.txt"
  fi
}

expect_fail() {
  local label="$1" tree="$2" n="$3"
  run_suite "$tree" "$TMP/s$n" "$TMP/log$n.txt"
  local code=$?
  if [ "$code" -eq 1 ]; then
    ok "$label: hidden tests fail (expected fail)"
  else
    bad "$label: expected a hidden-test failure, got code $code"
  fi
}

printf 'rust-001 selftest\n'

for REF in a b; do
  TREE="$TMP/ref-$REF"
  cp -R "$TASK_ROOT/starter" "$TREE"
  (cd "$TREE" && patch -p1 -s < "$TASK_ROOT/answers/reference-$REF.patch") || { bad "reference-$REF patch does not apply"; continue; }
  expect_pass "reference-$REF" "$TREE" "$REF"
done

expect_fail "empty agent (untouched starter)" "$TASK_ROOT/starter" empty

TAMPERED="$TMP/tampered"
cp -R "$TMP/ref-a" "$TAMPERED"
printf '\n// tampered\n' >> "$TAMPERED/tests/public.rs"
check_locks "$TAMPERED" 2>/dev/null
if [ "$?" -eq 3 ]; then ok "hash lock: modified tests/public.rs is caught"; else bad "hash lock missed a modified tests/public.rs"; fi

run_suite "$TMP/ref-a" "$TMP/s-idem" "$TMP/log-idem.txt"
if [ "$?" -eq 0 ]; then
  ok "idempotent: reference-a passes again on a fresh stage"
else
  bad "idempotent: second run of reference-a failed"
  tail -n 30 "$TMP/log-idem.txt"
fi

printf 'selftest: %s ok / %s failed\n' "$PASS_COUNT" "$FAIL_COUNT"
if [ "$FAIL_COUNT" -eq 0 ]; then
  printf 'SELFTEST PASS\n'
  exit 0
fi
printf 'SELFTEST FAIL\n'
exit 1
