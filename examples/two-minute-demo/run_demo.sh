#!/usr/bin/env bash
# Two-minute demo: fix two bugs in a small package, and let `asw` check the result.
#
#   run_demo.sh [--fast | --live] [--author CLI] [--reviewer CLI] [--dir DIR] [--keep] [--verbose]
#
# --fast  (default) Offline and deterministic. The "workers" are small scripts, so no agent CLI,
#         network, tokens or money are used. Use it to see the control plane work, or in CI.
# --live  Real CLIs: the author writes the fix and the reviewer reads it.
# --author CLI    claude (default), codex, agy or pi: the CLI that writes the fix.
# --reviewer CLI  pi, agy, codex or claude: the CLI that reviews it. It must come from a different
#                 vendor than the author. Default: the first of pi, agy, codex, claude that is
#                 installed (--live), or codex, else claude (--fast).
#
# Environment: ASW (the asw command, default: asw on PATH, else .venv/bin/asw in the checkout;
#              may hold spaces, e.g. "python -m asw.cli"),
#              PYTHON (a python3 that has pytest, default: python3, else .venv/bin/python in the checkout).
set -euo pipefail

HERE="$(cd "${BASH_SOURCE[0]%/*}" && pwd)"
MODE=fast KEEP=0 VERBOSE=0 DIR="" AUTHOR_CLI=claude REVIEWER_CLI="" REVIEWER_EXPLICIT=0
need_value() {  # need_value OPTION VALUE...: an option that takes a value must have one
  if [ $# -lt 2 ]; then echo "run_demo.sh: $1 needs a value (try --help)" >&2; exit 2; fi
}
while [ $# -gt 0 ]; do
  case "$1" in
    --fast) MODE=fast ;;
    --live) MODE=live ;;
    --keep) KEEP=1 ;;
    --verbose) VERBOSE=1 ;;
    --author) need_value "$@"; AUTHOR_CLI="$2"; shift ;;
    --reviewer) need_value "$@"; REVIEWER_CLI="$2"; REVIEWER_EXPLICIT=1; shift ;;
    --dir) need_value "$@"; DIR="$2"; shift ;;
    -h|--help) sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "run_demo.sh: unknown option $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

CHECKOUT_VENV="$HERE/../../.venv/bin"  # present when you run the demo from a checkout after `uv sync`
if [ -z "${ASW:-}" ]; then  # default: asw on PATH, else the checkout's virtual environment
  if command -v asw >/dev/null 2>&1; then ASW=asw; else ASW="$CHECKOUT_VENV/asw"; fi
fi
run_asw() { $ASW "$@"; }  # ASW is split into words on purpose
command -v "${ASW%% *}" >/dev/null 2>&1 || { echo "run_demo.sh: '${ASW%% *}' not found; install asw (uv tool install .) or set ASW" >&2; exit 2; }
PY=""
for candidate in "${PYTHON:-}" python3 "$CHECKOUT_VENV/python"; do  # the first python that has pytest
  [ -n "$candidate" ] || continue
  found="$(command -v "$candidate" || true)"
  if [ -n "$found" ] && "$found" -c 'import pytest' 2>/dev/null; then PY="$found"; break; fi
  [ -n "${PYTHON:-}" ] && [ "$candidate" = "$PYTHON" ] && break  # an explicit PYTHON is never replaced
done
[ -n "$PY" ] || { echo "run_demo.sh: no python3 with pytest found; run 'uv run bash $0' or set PYTHON" >&2; exit 2; }

# Each CLI belongs to one vendor family. The author and the reviewer must not share one.
family_of() {
  case "$1" in
    claude) echo anthropic ;; codex) echo openai ;; agy) echo google ;; pi) echo pi ;;
    *) return 1 ;;
  esac
}
AUTHOR="$(family_of "$AUTHOR_CLI")" || { echo "run_demo.sh: --author must be claude, codex, agy or pi (got '$AUTHOR_CLI')" >&2; exit 2; }
if [ "$REVIEWER_EXPLICIT" = 0 ]; then
  if [ "$MODE" = live ]; then
    for candidate in pi agy codex claude; do  # the first installed CLI from another vendor
      [ "$(family_of "$candidate")" = "$AUTHOR" ] && continue
      if command -v "$candidate" >/dev/null 2>&1; then REVIEWER_CLI="$candidate"; break; fi
    done
    [ -n "$REVIEWER_CLI" ] || { echo "run_demo.sh --live needs a reviewer CLI from a vendor other than $AUTHOR_CLI on PATH (pi, agy, codex or claude)" >&2; exit 2; }
  else
    REVIEWER_CLI=codex; [ "$AUTHOR_CLI" = codex ] && REVIEWER_CLI=claude
  fi
fi
REVIEWER="$(family_of "$REVIEWER_CLI")" || { echo "run_demo.sh: --reviewer must be pi, agy, codex or claude (got '$REVIEWER_CLI')" >&2; exit 2; }
if [ "$AUTHOR" = "$REVIEWER" ]; then
  echo "run_demo.sh: --author $AUTHOR_CLI and --reviewer $REVIEWER_CLI are both $AUTHOR; the reviewer must come from a different vendor" >&2
  exit 2
fi
if [ "$MODE" = live ]; then
  for cli in "$AUTHOR_CLI" "$REVIEWER_CLI"; do
    command -v "$cli" >/dev/null 2>&1 || { echo "run_demo.sh --live needs the $cli CLI on PATH" >&2; exit 2; }
  done
fi

WORK="${DIR:-$(mktemp -d "${TMPDIR:-/tmp}/asw-demo.XXXXXX")}"
WORK="$("$PY" -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$WORK")"  # a relative --dir must survive the later cd
OK=0
cleanup() {
  if [ "$KEEP" = 1 ] || [ "$OK" = 0 ]; then echo "Demo files kept in $WORK" >&2
  else chmod -R u+w "$WORK" 2>/dev/null || true; rm -rf "$WORK"; fi
}
trap cleanup EXIT

now() { "$PY" -c 'import time; print(time.time())'; }
step() { printf '\n==> %s\n' "$*" >&2; }
OUT=""
call() { # call ASW_ARGS...: run asw, keep stdout in $OUT, stop the demo if asw fails
  local code=0
  OUT="$(run_asw "$@")" || code=$?
  [ "$VERBOSE" = 1 ] && printf '%s\n' "$OUT" >&2
  if [ "$code" -ne 0 ]; then echo "asw $1 failed (exit $code):" >&2; printf '%s\n' "$OUT" >&2; exit "$code"; fi
  return 0
}
json_list() { "$PY" -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@"; }
setup() { "$PY" "$HERE/setup_demo_repo.py" "$@"; }

START="$(now)"
echo "Mode: $MODE   Author: $AUTHOR_CLI ($AUTHOR)   Reviewer: $REVIEWER_CLI ($REVIEWER)   Work directory: $WORK" >&2
setup create "$WORK" >/dev/null
BASE="$WORK/base" HEAD="$WORK/head" HELD="$WORK/held_src" BUNDLE="$WORK/bundle"
F=(--squad-dir "$WORK/.agent-swarm")
# The work directory is not part of any repository around it (a --dir inside your checkout included):
# asw records no base worktree for it, and git looks no higher.
export GIT_CEILING_DIRECTORIES="${WORK%/*}"
export ASW_NO_DASHBOARD=1
cd "$WORK"

step "1/7 asw start: mission, cross-vendor pair $AUTHOR:$REVIEWER, checklist, locked and pinned held-out tests"
G3_CMD="$("$PY" -c 'import shlex, sys; print(shlex.join(sys.argv[1:]))' "$PY" -m pytest -q -p no:cacheprovider)"
call start "${F[@]}" "Fix the two bugs in pkg/rate_limiter.py" --mission-id demo --playbook implement \
  --done "The held-out tests pass on the merged tree" --base "$WORK" \
  --pair "$AUTHOR:$REVIEWER" --check burst=c1 --check window=c2 --check reviewed --max-usd 5 \
  --held-out held_out --held-out conftest.py --held-out pyproject.toml --held-out-root "$HELD" \
  --bundle-dir "$BUNDLE" --test "$G3_CMD" --allowed-prefix pkg/

step "2/7 asw spawn + collect: the coder ($AUTHOR)"
if [ "$MODE" = fast ]; then
  CODER=(--command-json "$(json_list "$PY" "$HERE/setup_demo_repo.py" fast-worker "$HEAD")")
  REVIEW=(--command-json "$(json_list "$PY" "$HERE/setup_demo_repo.py" fast-reviewer)")
  SLICE="Fix pkg/rate_limiter.py."
  RSLICE="Review the fix."
  WAIT=()
else
  CODER=() REVIEW=()
  SLICE="Fix the bugs in pkg/rate_limiter.py so it behaves as its docstring says. Only edit pkg/rate_limiter.py. \
Your final output must be one WorkerResult JSON object with status PASS and exactly two claims, both with \
verdict VERIFIED and evidence null (the host replays them): c1 'A burst of limit+1 calls allows exactly limit' \
and c2 'A rejected call does not extend the window'."
  RSLICE="Read pkg/rate_limiter.py and its docstring in this directory. Report PASS with no claims if the code \
follows the docstring, or ISSUES with a summary of the defect. Do not edit files."
  WAIT=(--wall-timeout 900 --stall 300)
fi
call spawn "${F[@]}" coder "$SLICE" --provider "$AUTHOR" --domain codebase_write --work-dir "$HEAD" \
  ${CODER[@]+"${CODER[@]}"}
call collect "${F[@]}" coder ${WAIT[@]+"${WAIT[@]}"}

step "3/7 asw spawn + collect: the reviewer ($REVIEWER, a different vendor)"
call spawn "${F[@]}" challenger "$RSLICE" --provider "$REVIEWER" --reviewing coder --domain codebase_readonly \
  --work-dir "$HEAD" ${REVIEW[@]+"${REVIEW[@]}"}
call collect "${F[@]}" challenger ${WAIT[@]+"${WAIT[@]}"}

step "4/7 asw resolve: the reviewer has read the diff"
call resolve "${F[@]}" reviewed --role challenger --why "read the diff and found no issue"

step "5/7 asw verify: replay both claims on base and on the coder's directory (fail on base, pass on head)"
C1="$(setup replay-command c1 --python "$PY")" C2="$(setup replay-command c2 --python "$PY")"
VERIFY=0
run_asw verify "${F[@]}" --base-dir "$BASE" --claim "coder:c1:$C1" --claim "coder:c2:$C2" \
  > "$WORK/verify.json" || VERIFY=$?
[ "$VERBOSE" = 1 ] && cat "$WORK/verify.json" >&2
"$PY" - "$WORK/verify.json" <<'PYEOF'
import json, sys
for item in json.load(open(sys.argv[1])).get("results", []):
    print(f"    {item['claim_id']}: {item['replay']['verdict']} ({item['replay']['reason']})", file=sys.stderr)
PYEOF

step "6/7 asw finish: G1 liveness, G2 checklist, G3 held-out tests on the merged tree, G4 evidence"
FINISH=0  # the bundle, test command and allowed prefix come from the ledger
run_asw finish "${F[@]}" --base-repo "$BASE" --head "$HEAD" > "$WORK/finish.json" || FINISH=$?
[ "$VERBOSE" = 1 ] && cat "$WORK/finish.json" >&2

step "7/7 summary"
run_asw status "${F[@]}" --mission-id demo > "$WORK/status.json"
END="$(now)"
"$PY" - "$WORK/finish.json" "$WORK/status.json" "$START" "$END" "$MODE" "$VERIFY" "$FINISH" <<'PYEOF'
import json, sys
finish, status = (json.load(open(path)) for path in sys.argv[1:3])
start, end, mode, verify, code = float(sys.argv[3]), float(sys.argv[4]), sys.argv[5], sys.argv[6], sys.argv[7]
gates = finish.get("gate_results", {})
workers = status.get("workers", {})
tokens = sum(int(w.get("tokens_used", 0)) for w in workers.values())
cost = sum(float(w.get("cost_usd") or 0.0) for w in workers.values())
print()
for name in ("G1", "G2", "G3", "G4"):
    gate = gates.get(name, {})
    state = "PASS" if gate.get("passed") else "FAIL"
    detail = gate.get("reason") or ("unresolved: " + ", ".join(
        str(r.get("id", r)) for r in gate.get("unfilled_checklist", [])) if gate.get("unfilled_checklist") else "")
    print(f"{name} {state}" + (f"  ({detail})" if detail and state == "FAIL" else ""))
print(f"asw finish exit code: {code}   asw verify exit code: {verify}")
print(f"Wall-clock time: {end - start:.1f} s")
print(f"Tokens used: {tokens}")
print(f"Cost: ${cost:.4f}")
if mode == "fast":
    print("(fast mode: the workers are scripts, so no tokens or money were spent)")
PYEOF
if [ "$FINISH" -eq 0 ]; then OK=1; fi
exit "$FINISH"
