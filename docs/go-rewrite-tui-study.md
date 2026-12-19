---
title: "Go Rewrite & Persistent Animated TUI Study"
eyebrow: "AGENT-SWARM · MISSION GO-REWRITE-TUI · PINNED f231fab"
lead: "Four-vendor read-only investigation of rewriting agent-swarm from Python 3.13 to Go 1.26 and adding a persistent animated TUI (`asw watch --render-tui`). Adjudicated verdict: ship Path C (Python stdlib opt-in TUI) now, reject Path B direct SQLite reads, and reserve Path A (full Go rewrite) for a standalone distribution goal."
metrics: "Status=FINISHED (G1-G4 PASS),Verified=8/9 claims (1 deferred),Codebase=17 modules / 12.5k LOC,Tests=73 files / 1,113 tests,Mission Spend=$2.00"
---

## Executive Verdict

Across four model vendors (`anthropic`, `google`, `openai`, `deepseek`), the panel reached one clear architectural conclusion after cross-vendor adversarial challenge: **build Path C (Python stdlib opt-in TUI) first**, **reject Path B with direct `ledger.db` reads**, and **defer Path A (full Go rewrite)** unless single-binary, zero-Python distribution is chosen as an explicit standalone control-plane goal.

| Option | Effort | Runtime Deps | Parity & Security Risk | Verdict |
|---|---:|---|---|---|
| **Path C — Python stdlib opt-in TUI** (`asw watch --render-tui`) | **1–3 eng-days** (~200–400 LOC) | **0** (`pyproject.toml:12`) | **Low.** Reuses `LedgerStore`, `mission_state`, gates, and redactor in-process; keeps all 1,113 tests and offline sdist/wheel parity. Isolate a pure sanitized view-model so it transfers if Go happens later. | **Do now** |
| **Path B — Hybrid** (Python control plane + Go Bubble Tea `asw-tui`) | **4–8 eng-days** (~1–2k LOC) | Go binary + Python | **High for direct SQLite reads.** Duplicates state folding, gates, liveness, and 137-test redaction; bundling breaks `tests/test_offline_build.py:35-73` pure-Python artifact parity. Viable only later as an optional consumer of redacted JSON snapshots, not direct DB reads. | **Reject direct-DB variant** |
| **Path A — Full Go rewrite** (`cmd/asw` + Bubble Tea) | **25–40+ eng-days** (~12.5k LOC) | `modernc.org/sqlite` + Bubble Tea | **High.** Eliminates Python 3.13 & `sys.executable` shims and produces one static binary, but must re-engineer a battle-tested security engine (`redact.py`, `ownership.py`, `logfilter.py`) and port 1,113 mostly in-process tests (`cli.main()` + `capsys`). | **Defer unless single-binary distribution is the goal** |

:::split
:::keep
**Why Path C wins now**

- Keeps zero runtime dependencies (`pyproject.toml:12`) and offline sdist/wheel parity (`tests/test_offline_build.py:35-73`).
- Reuses `LedgerStore`, `mission_state`, `evaluate_gates`, and `redact_output` directly — zero drift on `I1–I11`.
- Delivers the exact persistent animated TUI UX (`asw watch --render-tui`) in 1–3 days.
- Isolating a pure sanitized snapshot/view-model makes future migration to Go clean if Path A is ever pursued.
:::cut
**Why Path B (direct DB reads) was rejected**

- A Go TUI opening `ledger.db` directly must re-implement event folding, gate evaluation, held-out path redaction, `redact.py` (137 tests), and WAL/symlink/super-journal safety checks (`store.py:163-188,314`).
- Bundling a platform binary breaks pure-Python wheel/sdist identity (`test_offline_build.py:59-73`) and adds multi-arch packaging overhead.
- If a Go TUI helper is ever built without a full Go rewrite, it should consume versioned, already-redacted JSON frames from Python — never raw SQLite.
:::

---

## Mission Panel & Evidence Ledger

All codebase facts were anchored to pinned commit `f231fabcdd4b77650270967c512bfbd466021863`. Every `VERIFIED` claim was independently re-verified by the lead with SHA-256 artifact hashes (`asw verify`); runtime acceptance (`TUI-2`) was honestly recorded `NOT_VERIFIED` (exit 2 on `asw watch --render-tui --once`, which does not exist yet) and formally deferred via `asw decide`.

| Wave | Role | Harness / Provider | Model / Effort | Claims | Cost |
|---|---|---|---|---|---:|
| 0 | `cartographer` | `claude` / `anthropic` | `claude-sonnet-5-5` / `medium` | `CART-1` verified | $0.33 |
| 1 | `go-core` | `pi` / `pi` (Google) | `google-vertex/gemini-4-neon` / `medium` | `GO-1`, `GO-2` verified | $0.47 |
| 1 | `tui-design` | `codex` / `openai` | `gpt-6.2-sol` / `medium` | `TUI-1` verified (`TUI-2` deferred) | $0.00* |
| 1 | `test-parity` | `pi` / `pi` (DeepSeek) | `deepseek/deepseek-flash` / `high` | `TEST-1`, `TEST-2` verified | $0.05 |
| 2 | `challenger` | `claude` / `anthropic` | `claude-opus-5-5` / `medium` | `CHAL-1`, `CHAL-2` verified | $1.15 |

*\*Codex CLI reports `$0.00` token billing under subscription auth.*

**Published ledger artifacts:** `.agent-swarm/go-rewrite-tui/result.json` · `.agent-swarm/go-rewrite-tui/resume.md` · `.agent-swarm/go-rewrite-tui/decisions.tsv`

---

## Go Control-Plane Rewrite Audit

Auditing all 17 Python 3.13 stdlib modules (`12,531 LOC`) surfaced four concrete technical frontiers that govern any future Go rewrite (`GO-1`, `GO-2`, `TEST-1`, `CHAL-1`):

### 1. Regex & RE2 Parity (`src/asw/redact.py`) — #1 Porting Risk

- **Exact non-RE2 counts:** `guard.py` has **0/4** non-RE2 regexes; `policy.py` has **1/2** (`_VENDOR_LABEL` at `policy.py:57-62`); `redact.py` has **15/41** `re.compile` sites using lookarounds, backreferences, or conditionals once composed (`151, 278, 281, 285, 360, 364, 366, 373, 381, 392, 421, 432, 433, 436, 571`), plus `\Z` at `173, 385, 421, 831` and `sys._getframe(1)` at `1372`.
- **Challenger falsification of "~150 LOC scanners":** `_sequence_ranges`/`_osc_end` alone take ~50 LOC (`redact.py:176-225`); the auth-header rule requires quote state, conditional groups, and Python's `match(text, pos, limit)` where lookbehind still inspects text *before* `pos` (`294-359` — slicing in Go breaks that).
- **Hidden parity trap on the remaining 26 "RE2-safe" patterns:** Compiling under RE2 is not behavioral parity. Python `str` `\s`, `\w`, and `\b` are Unicode while Go RE2's are ASCII, and Python `$` matches before a trailing `\n` (`redact.py:141`) while Go RE2's default `$` does not.
- **Test surface:** **137** dedicated redaction tests across 6 suites (`test_redaction_engine`, `test_redaction_boundaries`, `test_fix3_redact`, `test_fix4_redact`, `test_pr1_redact`, `test_review_redaction`). Avoid `dlclark/regexp2` (reintroduces PCRE ReDoS on untrusted logs) and budget `redact.py` as a full security-engine port gated by differential fuzzing.

### 2. SQLite WAL & Read-Only Semantics (`store.py`, `fsutil.py`, `audit.py`)

- **Driver pick:** `modernc.org/sqlite` (pure Go, CGo-free, single cross-compilable binary) beats `mattn/go-sqlite3` (CGo cross-compile friction) and `ncruces/go-sqlite3` (WASM VFS overhead).
- **Pooling requirement:** Pass per-connection PRAGMAs in the DSN (`_pragma=busy_timeout(5000)&_pragma=synchronous(FULL)&_pragma=journal_mode(WAL)&_pragma=foreign_keys(ON)&_txlock=immediate`) so `database/sql` pooling never drops `BEGIN IMMEDIATE` or durability settings. Replace macOS `/sbin/mount` shell-out with `syscall.Statfs`.
- **Challenger catch on `?mode=ro`:** `status_events` uses `mode=ro` (`store.py:404-429`), but SQLite `mode=ro` on a WAL database is **not** strictly side-effect-free (`audit.py:6` and `fsutil.py:331` open private copies because opening the original can create `-shm` or checkpoint WAL). Any Go reader must also replicate symlink, hard-link, super-journal (`store.py:163-188`), and local-FS (`store.py:314`) guards.

### 3. Self-Invocation Shims, FIFOs & OS Process Identity

- **4 `sys.executable` sites** (`cli.py:3227`, `logfilter.py:108`, `policy.py:436`, `policy.py:890`) collapse cleanly into internal Go subcommands (`asw _hook`, `asw _exec`, `asw _filter`, `asw watch`) via `os.Executable()` + `ExtraFiles` + `syscall.Exec`.
- **Upgrade contract:** Persisted hooks (`policy.py:381,436-443`) rely on `stable_path` (`resources.py:101`; `test_homebrew_paths.py:114`) so hooks survive Homebrew Cellar upgrades — any Go `asw _hook` must preserve upgrade-stable binary paths.
- **Go OS pitfalls:**
  - macOS `kqueue` netpoller **cannot poll FIFOs** (`logfilter.py:439,510`), so `_Sidecar` needs a blocking goroutine or `unix.Select` + dummy `O_WRONLY` fd.
  - `start_new_session=True` (`spawn.py:1269`, `verify.py:89`) requires `SysProcAttr{Setsid: true}`, not `Setpgid: true` alone.
  - Signal re-raise (`logfilter.py:595-596`) requires `signal.Reset` + `syscall.Kill`.
  - Process-ownership `pid_start` checks (`spawn.py:220-265`) and `dev/ino` pinning (`ownership.py:29-125`) map to `x/sys/unix` `Openat`/`Fstat` + `/proc` or `ps`/`sysctl`.

### 4. Test & Contract Parity (`TEST-1`, `TEST-2`)

- **Suite inventory:** `73` `test_*.py` files / `1,113` `def test_` functions (`24` watch tests: 11 layout, 7 refresh, 6 safety).
- **Portability split:** Most CLI/ledger tests invoke `cli.main()` in-process with `capsys` (`tests/test_unhobble_b.py:107`), and watch/packaging tests rely on Python `monkeypatch`. A full Go rewrite needs a subprocess JSON contract harness plus ported Go `*_test.go` unit/property suites and byte-exact `//go:embed` assets (`agentswarm.toml`, `doctrine/**`, `skills/agent-swarm-skill/**`).

---

## Persistent Animated TUI Specification (`asw watch --render-tui`)

Opt-in `--render-tui` leaves plain `asw watch`, `--once`, and non-TTY/piped execution unchanged.

> **Note (2026-12-20):** Since commit `5747def`, the TUI is the default for `asw watch` in a terminal; `--no-render-tui`, pipes and `--once` give plain text.

### 4 Blockers Caught by `challenger` (`CHAL-2`) — Must Fix Before Implementation

:::split
:::card 1. Process Churn (`ps` Fork Storm)
`render_dashboard` calls `_needs_collect` per worker (`cli.py:1680`) → `worker_exited` → `_process_info` → `ps` subprocess (5s timeout, `spawn.py:216-226,353-367`). Running that at 10 FPS with 8 live workers forks ~80 `ps`/s and freezes input on a slow `ps`.

**Fix:** Compute liveness, gates, and redaction strictly once per **1.0s poll** into an immutable sanitized snapshot; animation frames only paint that snapshot.
:::card 2. Terminal Height Clipping & Alt-Screen
`cmd_watch` reads only `.columns` (`cli.py:1773`), never `.lines`. Any frame taller than the pane scrolls, breaking `\x1b[H` home and flooding scrollback at the animation rate.

**Fix:** Use alternate screen (`\x1b[?1049h`) for `--render-tui` (plain `watch` stays main-screen), clip strictly to `rows`, omit trailing `\n` on the final row, show `+N more workers`, and print one final sanitized summary + `result.json` path on exit.
:::

:::split
:::card 3. Signal & Terminal Teardown
`cmd_watch` catches only `KeyboardInterrupt` (`cli.py:1823-1824`) with no `SIGTERM`, `SIGHUP`, `SIGTSTP`, or `SIGWINCH` handlers. Killing a raw/cbreak alt-screen process with `SIGTERM` leaves the pane wedged.

**Fix:** Use `cbreak` (keep `ISIG`), `try/finally` + `SIGTERM`/`SIGHUP` handlers unwinding to one restore path, `SIGTSTP`/`SIGCONT`, flag-only `SIGWINCH`, require both stdin & stdout TTYs, and fall back to plain watch on `TERM=dumb`.
:::card 4. Finish Race & Mission Jump
`cli.py:1387-1396` commits `FINISHED` → `publish()` writes `result.json` → prunes worktrees → clears `current`. Once `current` clears, `status_events` jumps to the latest `mission_init` (`store.py:411-417`), which may be another mission.

**Fix:** Hold the finished mission on screen until `current` names a *new* mission (or user unpins `m`), and show `publishing...` → after a grace period `result.json missing: rerun asw finish` (`projections.py:5-8`).
:::

### Cadence, Sanitization & Controls

- **Frame cadence:** Default to **4 FPS** while any worker is `RUNNING`; drop to **0 FPS** (1.0s data poll only) when standby, paused, finished, waiting, or `ASW_NO_ANIM=1`. Write only on frame delta in one buffered write. `NO_COLOR` disables color only, not motion.
- **Sanitization order (every dynamic field & error):** `redact_output` → held-out path redaction → `one_line()` (replaces non-printables with spaces — never deletes, so split secrets cannot rejoin) → width-clip → wrap in trusted ANSI. Pure ASCII wings and borders prevent East-Asian / ambiguous-width drift (`_watch_char_width`).
- **Keybindings:** `q` quit · `Space` pause/resume animation · `d` toggle worker detail · `e` toggle sanitized event feed · `m` pin mission or follow `current`.
- **Launcher focus & scope:** Keep `--render-tui` opt-in rather than enabling it unconditionally on all launchers until live Rex/Herdr checks confirm focus (`herdr-core` `terminal.open` at `cli.py:3273-3275` passes no explicit no-focus flag). Note also `0.2.0-improvements.md:133` ("without building a stateful line-diff TUI engine") — confirm superseding that roadmap constraint before starting Path C implementation.
- **Note (2026-12-20):** The TUI is the default for `asw watch` in a terminal since commit `5747def`; `--no-render-tui`, pipes and `--once` give plain text.

---

## TUI Mockups (`asw watch --render-tui`)

All frames use pure ASCII borders and Scout wing poses derived from `site/scout.svg:11-21` so column alignment never glitches across macOS/Linux terminals or fonts.

```text title="Scout Wing Animation Cycle (site/scout.svg geometry · 4 FPS active / 0 FPS idle)"
  Standby (0 FPS)         Active Wave (4 FPS loop)                 Finished (0 FPS)
       /\                 Frame 0    Frame 1    Frame 2   Frame 3       /\
      |<o>|               \ <o> /    --<o>--    / <o> \   --<o>--      \<+>/  PASS
       \/                   \v/        \v/        \v/       \v/        /<!>\  ISSUES
```

```text title="A. Wide Pane (>= 80 cols) — Active Wave"
+--------------------------------------------------------------------------------+
| NEXT: wait for 2 running workers (or run `asw collect test-parity` now)        |
+--------------------------------------------------------------------------------+
|  \ <o> /  AGENT-SWARM  go-rewrite-tui   [ACTIVE · Wave 1]    $0.85 | 418k tok  |
|    \v/    Follow: current · poll 1.0s · anim 4fps [LIVE]     00:48 elapsed     |
+--------------------------------------------------------------------------------+
| CHECKS  [x] map  [ ] go-core  [ ] tui-design  [ ] test-parity  [ ] challenge   |
+--------------------------------------------+-----------------------------------+
| WORKERS (4)                                | DETAIL [d] · tui-design           |
| ROLE          STATE     MODEL        TIME  | harness : codex (openai)          |
| test-parity   COLLECT ! deepseek-fl  00:46 | effort  : medium (OS_SANDBOX)     |
| go-core       RUNNING * gemini-4     00:48 | log age : 2s ago (streaming)      |
| tui-design    RUNNING * gpt-6.2-sol  00:48 | tokens  : 142k · cost: $0.00      |
| cartographer  DONE    + sonnet-5-5   01:03 | status  : reading cli.py:1662     |
+--------------------------------------------+-----------------------------------+
| GATES  G1 [..] live   G2 [..] 1/5   G3 [--] n/a   G4 [..] 1/1                  |
| EVENT  09:47:39 test-parity exited (ready for `asw collect test-parity`)       |
+--------------------------------------------------------------------------------+
| [q] quit  [Space] pause  [d] detail  [e] events  [m] mission:follow   ?mode=ro |
+--------------------------------------------------------------------------------+
```

```text title="B. Narrow Split Pane (< 60 cols — right-hand Rex/Herdr pane)"
+----------------------------------------------+
| NEXT: asw collect test-parity                |
+----------------------------------------------+
| \ <o> / go-rewrite-tui  [W1 · $0.85 · 00:48] |
| CHECKS  1/5 resolved                         |
+----------------------------------------------+
| WORKERS                                      |
| ! test-parity   COLLECT  (exited 2s ago)     |
| * go-core       RUNNING  00:48  gemini-4     |
| * tui-design    RUNNING  00:48  gpt-6.2-sol  |
| + cartographer  DONE     01:03  sonnet-5-5   |
+----------------------------------------------+
| G1 .. | G2 1/5 | G3 -- | G4 1/1              |
| [q] quit [Space] pause [d] detail [m] follow |
+----------------------------------------------+
```

*In `< 60 cols`, `needs_collect` workers sort to the top so `NEXT:` and the actionable worker never clip off-screen; if height clips, the bottom worker row collapses to `+N more workers`.*

```text title="C. Persistent Lifecycle — Standby -> Finished (same process, zero restart)"
+---------------------------------------+  +---------------------------------------+
| NEXT: run `asw start` for new mission |  | NEXT: finished (press m to switch)    |
+---------------------------------------+  +---------------------------------------+
|   /\    AGENT-SWARM  [STANDBY]        |  |  \<+>/  go-rewrite-tui [DONE · $2.00] |
|  |<o>|  .agent-swarm/current: none    |  |  G1 PASS | G2 PASS | G3 N/A | G4 PASS |
|   \/    Watching for mission_init...  |  |  Claims: 8/9 verified (1 deferred)    |
|                                       |  |  Result: .agent-swarm/go-rewrite-tui/ |
| Last finished: go-rewrite-tui ($2.00) |  |           result.json [ready]         |
| [q] quit   [m] browse past missions   |  | [Holding until new current · q exit]  |
+---------------------------------------+  +---------------------------------------+
```

---

## Next Steps & Open Runtime Checks

Before starting a Path C implementation mission:

1. **Confirm scope override:** Approve superseding `0.2.0-improvements.md:133` ("without building a stateful line-diff TUI engine") with a small opt-in stdlib full-frame `--render-tui` renderer.
2. **Minimum test suite (`CHAL-2`):** Zero `ps` forks between 1.0s polls; frame rows never exceed pane rows; full TTY restoration after `q`, `Ctrl-C`, `SIGTERM`, and uncaught exceptions; resize handling; `FINISHED` before `result.json` appears; `current` cleared while another newer mission exists; unchanged plain, `--once`, and piped output; control-character sanitization across every panel.
3. **Live pane verification (`TUI-2`):** Run in Rex and both Herdr modes to verify `?1049h` alternate-screen behavior, lead pane focus retention, and SQLite WAL commit latency / `-wal` growth under a sustained `BEGIN IMMEDIATE` writer.
