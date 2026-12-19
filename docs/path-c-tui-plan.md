# Path C Implementation Plan: Persistent Animated TUI (`asw watch --render-tui`)

- **Target repo:** `agent-swarm` (`src/asw/`)
- **Playbook:** `Implement`
- **Runtime constraint:** Pure Python stdlib only (`pyproject.toml` `dependencies = []`, zero new runtime dependencies, `tests/test_offline_build.py` must stay green)
- **Design lineage:** Verified findings from mission `go-rewrite-tui` (`docs/go-rewrite-tui-study.md`, claims `TUI-1`, `CHAL-1`, `CHAL-2`)

---

## 1. Objective & Scope

Add a persistent, animated terminal dashboard behind `asw watch --render-tui` and make the `agent-swarm` launcher open it in the side watch pane (Rex, Herdr, Herdr-Core).

### In scope
1. **New module `src/asw/tui.py`** (~320–400 LOC, Python stdlib only):
   - Colorized 5-stop `agent-swarm` ASCII logo + animated Scout wing emblem (from `site/scout.svg:4-8`).
   - Six role visual identities (`lead`, `worker`, `scout`, `challenger`, `reviewer`, `judge`) with distinct colors, fixed 3-cell icons, and 4 FPS working animations.
   - Pure frame renderer `render_tui_frame(...)` with strict sanitization order and responsive layouts (`>= 80`, `60–79`, `< 60` cols) plus height clipping.
   - Decoupled persistent runtime `run_tui(...)` (1.0 s ledger/process snapshot poll isolated from 4 FPS animation tick; alternate screen; raw `cbreak` keybindings; full signal & terminal restoration).
2. **CLI & launcher wiring in `src/asw/cli.py`:**
   - Add `--render-tui` flag to `asw watch` (and `asw status --watch`).
   - Route `cmd_watch` to `tui.run_tui(...)` when `--render-tui` is set.
   - Update `build_launch_plan` `watch_argv` to include `--render-tui` *before* `--squad-dir` so `watch_argv[-1]` stays `squad_path` and `watch_argv[:3]` stays unchanged.
3. **Tests:**
   - New `tests/test_tui.py` covering all invariants below.
   - Update `tests/test_wheel_and_onboarding.py:275` for the updated `watch_argv`.
   - Keep all 24 existing watch tests (`test_watch_layout.py`, `test_watch_safety.py`, `test_homebrew_paths.py`, `test_launcher_modes.py`, `test_squad_location.py`) passing without regression.

### Explicit non-goals
- No third-party TUI libraries (`textual`, `rich`, `urwid`, `prompt_toolkit`) and no stdlib `curses` (256-color cap breaks the 24-bit brand gradient and mangles split-pane resizing).
- No Go rewrite or standalone helper binary.
- No changes to the SQLite ledger schema, `store.py` write path, or plain `asw watch` (without `--render-tui`).
- No mutating actions from the TUI (strictly read-only observer; never writes to `ledger.db` or `.agent-swarm/`).

---

## 2. Hard Invariants (Must Hold & Be Tested)

| ID | Invariant | Requirement |
| --- | --- | --- |
| **I-TUI-1** | **Poll/paint decoupling** | Ledger polling (`store.status_events`) and process liveness (`_needs_collect` / `worker_exited`) run ONLY on the poll cadence (`args.interval`, default `1.0s`). Animation ticks (`0.25s`, 4 FPS) MUST ONLY increment `frame_idx` and re-render from the cached `TuiSnapshot` — **zero** SQLite reads and **zero** `ps` subprocess forks on animation ticks. |
| **I-TUI-2** | **0 FPS when idle** | When no worker is actively `RUNNING` (standby, all workers done/failed/waiting, mission finished), or when paused (`Space`), or when `ASW_NO_ANIM=1`, the loop MUST sleep until the next poll interval or stdin event (0 animation wakeups). |
| **I-TUI-3** | **Strict sanitization order** | Every untrusted string (mission ID, objective, role name, model, state, error message, latest event summary, result path) MUST pass through: `redact_output(val, secrets)` -> `redact_held_out(..., spellings)` -> `one_line(...)` -> `_watch_clip(..., width)` **BEFORE** any ANSI color/style codes or box borders are wrapped around it. Untrusted ANSI/OSC/CSI escapes or secrets must never leak into the rendered frame. |
| **I-TUI-4** | **Read-only + safe lifecycle** | Uses `store.status_events(mission_id, previous)` (read-only `?mode=ro`). Handles missing ledger (`standby` screen), mission start, wave progress, failure, `FINISHED` state (even after `.agent-swarm/current` is cleared — holds the finished mission instead of flashing back to empty standby until a new mission starts), `result.json` publishing grace period (`publishing result.json...` while `FINISHED` and file not yet on disk), and smooth switch when `.agent-swarm/current` advances to a new mission (unless user pinned with `m`). |
| **I-TUI-5** | **Terminal & signal hygiene** | Interactive TTY mode enters alternate screen (`\x1b[?1049h`), hides cursor (`\x1b[?25l`), switches stdin to `tty.setcbreak` (preserving `Ctrl-C`), wraps full-frame paints in synchronized update (`\x1b[?2026h`...`\x1b[?2026l`), clips every frame to exact `(cols, rows)` (both width and height — never scrolls the pane), and unconditionally restores termios + cursor (`\x1b[?25h`) + main screen (`\x1b[?1049l`) on normal exit (`q`), `KeyboardInterrupt`, `SIGTERM`, `SIGHUP`, and around `SIGTSTP`/`SIGCONT`. Re-queries terminal size immediately on `SIGWINCH`. |
| **I-TUI-6** | **Non-TTY & `--once` safety** | When `--once` is passed OR `not sys.stdout.isatty()` OR `not sys.stdin.isatty()`, `run_tui` MUST NOT call `termios`, MUST NOT emit alternate-screen escapes (`\x1b[?1049h`), and MUST print a clean single frame. When waiting with `--once` and non-TTY, output MUST include `"asw watch: waiting"` so `tests/test_homebrew_paths.py:143` passes untouched. |

---

## 3. Visual Specification

### 3.1 Brand Logo & Color Modes (`site/scout.svg:4-8`, `site/site.css:107`)

Color mode detection (`detect_color_mode(env, is_tty)`):
- `"none"` if `NO_COLOR` is set and non-empty, or `TERM == "dumb"`, or `not is_tty` (unless overridden in tests).
- `"truecolor"` if `COLORTERM` contains `"truecolor"` or `"24bit"`.
- `"256"` if `"256color"` in `TERM`.
- `"16"` otherwise.

5-stop horizontal gradient interpolated across logo columns (`t in [0.0, 1.0]`):
1. `0.00`: `#D9704F` (Coral, RGB `217,112,79`, 256-col `173`)
2. `0.28`: `#F44B69` (Rose, RGB `244,75,105`, 256-col `204`)
3. `0.55`: `#7746EE` (Violet, RGB `119,70,238`, 256-col `99`)
4. `0.80`: `#1275F7` (Cobalt, RGB `18,117,247`, 256-col `33`)
5. `1.00`: `#29B8FA` (Cyan, RGB `41,184,250`, 256-col `39`)

Logo variants:
- **Standby splash** (shown when waiting for `asw start`, width `>= 80`): 5-line colorized Scout emblem + `agent-swarm` ASCII wordmark + `"asw watch: waiting (...)"` + `"Next: asw start"`.
- **Active compact header** (3 lines, width `>= 60`): 3-row Scout wing emblem (animates through 4 wing-flap frames when any worker is `RUNNING`; folds to `|/\ |` / `|< >|` / `  \/ ` when idle) beside mission ID, status badge, wave counter, elapsed time, and `poll: 1.0s  anim: 4fps|0fps`.
- **Narrow header** (width `< 60`): 1-line compact logo `\<>/ agent-swarm [STATE]`.

### 3.2 Six-Role Identity System (Colors, Icons & 4-Frame Animations)

All icons are **strictly 3 terminal columns wide** in every frame to prevent column jitter. Default glyph mode uses pure ASCII when `ASW_ASCII=1` or locale encoding is not UTF-8; users can toggle live with `[a]`.

| Canonical Role | Hex (TrueColor) | 256-Col | 16-Col | Idle / Done (Unicode / ASCII) | Working 4-Frame Cycle (Unicode) | Working 4-Frame Cycle (ASCII) |
| --- | --- | --- | --- | --- | --- | --- |
| `lead` | `#9369EF` | `141` | `95` | ` ◆ ` / `<*>` | ` ◈ `, ` ◇ `, ` ◆ `, ` ◇ ` | `<*>`, `(-)`, `<+>`, `(-)` |
| `worker` | `#3B9BFF` | `75` | `94` | ` ■ ` / `[#]` | ` ◰ `, ` ◳ `, ` ◲ `, ` ◱ ` | `[\|]`, `[/]`, `[-]`, `[\]` |
| `scout` | `#29B8FA` | `39` | `96` | ` » ` / `\|o\|` | `╲●╱`, `─●─`, `╱●╲`, `─●─` | `\o/`, `-o-`, `/o\`, `-o-` |
| `challenger` | `#F44B69` | `204` | `91` | ` × ` / `!X!` | ` ╳ `, ` ◇ `, ` ✦ `, ` ◇ ` | `>!<`, `-X-`, `<!>`, `-X-` |
| `reviewer` | `#E88D4F` | `209` | `93` | ` ◎ ` / `(o)` | `◉··`, `·◉·`, `··◉`, `·◉·` | `o..`, `.o.`, `..o`, `.o.` |
| `judge` | `#34D399` | `78` | `92` | ` § ` / `=^=` | `╲▲╱`, `═▲═`, `╱▲╲`, `═▲═` | `\^/`, `=^=`, `/^\`, `=^=` |

**Role classification helper `classify_role(role_name: str, details: Mapping[str, Any] | None = None) -> str`:**
1. Exact match (case-insensitive) against `{"lead", "worker", "scout", "challenger", "reviewer", "judge"}`.
2. Substring heuristics on lowercased `role_name`:
   - `"lead"`, `"orchestrat"` -> `"lead"`
   - `"scout"`, `"cartograph"`, `"recon"`, `"explor"`, `"map"` -> `"scout"`
   - `"challeng"`, `"adversar"`, `"redteam"`, `"attack"` -> `"challenger"`
   - `"review"`, `"audit"`, `"verify"`, `"verif"`, `"lens"` -> `"reviewer"`
   - `"judge"`, `"arbit"`, `"panel"` -> `"judge"`
   - Anything else (e.g., `"go-core"`, `"tui-design"`, `"coder"`) -> `"worker"`.

### 3.3 Responsive Layout & Keybindings

- **Width `>= 80`:** Header (3 lines) + Action bar (`Next: ...`) + Worker table (`ICON ROLE NAME MODEL STATE ELAPSED TOKENS`) + Gate bar (`G1..G4` + checklist `resolved/total`) + Recent events pane (toggleable with `e`, fills remaining vertical rows) + Footer keybind bar.
- **Width `60–79`:** Drops `MODEL` and `TOKENS` columns; keeps `ICON ROLE NAME STATE ELAPSED`, compact gates, and trimmed footer.
- **Width `< 60`:** 1-line header, `Next:` line, 1-line-per-worker compact cards (`ICON NAME STATE`), compact gates, 1-line footer.
- **Height clipping:** Compute available rows strictly from `rows`. Header + action + gates + footer take priority; worker rows and events pane share remaining height with `+N more` overflow line if truncated. Output line count MUST satisfy `len(lines) <= rows`.

Keybindings (handled via `select.select` on stdin in `cbreak` mode):
- `q` / `Q`: clean quit (`EXIT_OK`).
- `Space`: pause/resume animations (drops to 0 FPS while paused; poll continues).
- `a`: toggle Unicode / pure-ASCII icons and box borders.
- `e`: toggle recent-events panel visibility.
- `m`: toggle pin on current mission ID vs. auto-follow `.agent-swarm/current`.

---

## 4. Exact Module & Interface Contract

Keep this contract frozen across Wave 1 so `src/asw/tui.py` and `src/asw/cli.py` integrate cleanly on the first merge.

### 4.1 `src/asw/tui.py` Public API

```python
@dataclass(frozen=True)
class WorkerRow:
    name: str              # sanitized role/worker name
    role_kind: str         # one of: lead, worker, scout, challenger, reviewer, judge
    state: str             # spawning | running | needs collect | done | failed | reaped | waiting
    animating: bool        # True only when actively running and not exited
    model: str             # sanitized model name or "—"
    elapsed: str           # e.g. "01:28" or "—"
    tokens: str            # e.g. "42.1k" or "—"

@dataclass(frozen=True)
class EventLine:
    timestamp: str         # HH:MM:SS (sanitized)
    role_kind: str
    role_name: str
    kind: str              # e.g. DONE, RUN, WARN, PLAN, VERIFY
    summary: str           # sanitized single-line text

@dataclass(frozen=True)
class TuiSnapshot:
    mode: str              # "waiting" | "active" | "finished"
    reason: str            # non-empty when mode == "waiting" (already redacted)
    mission_id: str
    status: str            # ACTIVE | FINISHED | ABORTED | ""
    playbook: str
    objective: str
    wave: int
    next_action: str
    checks_done: int
    checks_total: int
    gates: tuple[tuple[str, str], ...]   # (("G1", "ok"|"BLOCK"), ..., ("G3", "ok"|"pending"|"off"|"BLOCK"))
    workers: tuple[WorkerRow, ...]
    events: tuple[EventLine, ...]        # newest 8 events, redacted
    result_path: str
    result_ready: bool                   # True iff mode == "finished" and result.json exists
    event_count: int
    has_running: bool                    # True iff any worker.animating is True

@dataclass
class TuiOptions:
    color_mode: str = "truecolor"        # "none" | "16" | "256" | "truecolor"
    ascii_only: bool = False
    paused: bool = False
    show_events: bool = True
    pinned_mission: str | None = None
    interval: float = 1.0
    anim_fps: float = 4.0

def detect_color_mode(env: Mapping[str, str], *, is_tty: bool) -> str: ...
def classify_role(role_name: str, details: Mapping[str, Any] | None = None) -> str: ...
def build_snapshot(
    state: MissionState,
    now: str,
    replayed: set[str] | None,
    *,
    spellings: list[str],
    events: Sequence[LedgerEvent],
    result_path: Path,
    needs_collect_fn: Callable[[dict[str, Any], str], bool],
    age_seconds_fn: Callable[[str, str], float | None],
) -> TuiSnapshot: ...
def waiting_snapshot(reason: str) -> TuiSnapshot: ...
def render_tui_frame(
    snapshot: TuiSnapshot,
    *,
    width: int,
    height: int,
    frame_idx: int = 0,
    options: TuiOptions | None = None,
) -> str: ...
def run_tui(
    *,
    squad_dir: str | Path,
    mission_id: str | None,
    interval: float,
    once: bool,
    poll_fn: Callable[[str | None], TuiSnapshot],
    env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stdin: TextIO | None = None,
) -> int: ...
```

**Why `poll_fn` is injected into `run_tui`:**
- `cli.py` owns ledger identity checking (`st_dev, st_ino, st_ctime_ns`), `LedgerStore`, `read_current`, `mission_state`, `replayed_claims`, `held_out_redactions`, and `_needs_collect` — zero circular imports and zero duplicated ledger-opening logic.
- `tests/test_tui.py` can inject a deterministic `poll_fn` + counter to **prove** `I-TUI-1` (e.g., 8 animation ticks fire while `poll_count` increments only once!) and **prove** `I-TUI-2` (0 wakeups when `has_running=False`).

### 4.2 `src/asw/cli.py` Changes (Minimal & Surgical)

1. `_build_parser()`:
   - On `watch` (`src/asw/cli.py:3121-3123`): add `watch.add_argument("--render-tui", action="store_true", help="render the persistent animated TUI")`.
   - On `status` (`src/asw/cli.py:3081-3084`): add `status.add_argument("--render-tui", action="store_true", help="with --watch, render the persistent animated TUI")`.
2. `cmd_watch(args)` (`src/asw/cli.py:1764-1824`):
   - When `not getattr(args, "render_tui", False)`: existing plain-text path runs **100% unchanged**.
   - **Note (2026-12-20):** The TUI is now the default for `asw watch` in a terminal since commit `5747def`; `--no-render-tui`, pipes and `--once` give plain text.
   - When `args.render_tui` is True: create a small closure `poll_snapshot(pinned_mission_id)` reusing the exact `stat` identity check, `store.status_events(...)`, `mission_state`, `replayed_claims`, `held_out_redactions`, and error redaction from `cmd_watch` — plus holding the last `FINISHED` snapshot when `read_current` returns `None` until a new mission ID appears — then delegate to `tui.run_tui(...)`.
3. `build_launch_plan(...)` (`src/asw/cli.py:3226-3233`):
   ```python
   watch_argv = [
       resources.stable_path(sys.executable),
       "-m",
       "asw.cli",
       "watch",
       "--render-tui",
       "--squad-dir",
       squad_path,
   ]
   ```
   - Preserves `watch_argv[:3]` (`tests/test_wheel_and_onboarding.py:491`) and `watch_argv[-1] == squad_path` (`tests/test_squad_location.py:36,41`).
   - Update `tests/test_wheel_and_onboarding.py:275` to include `"--render-tui"`.

---

## 5. Wave Plan for `agent-swarm` Execution

| Wave | Role | Owned Files (Disjoint) | Deliverable |
| --- | --- | --- | --- |
| **Wave 1** | `worker-tui` | `src/asw/tui.py` | Implement full stdlib TUI module: 5-stop colorized ASCII logo, 6 role palettes/icons/4-frame animations, `build_snapshot`, `waiting_snapshot`, `render_tui_frame` (sanitization-first, responsive widths, height clipping), `run_tui` (alt-screen, `cbreak`, `select`, signal restore, 0-FPS idle, decoupled poll/paint). |
| **Wave 1** | `worker-cli` | `src/asw/cli.py`, `tests/test_wheel_and_onboarding.py` | Wire `--render-tui` on `watch` & `status --watch`, add `poll_snapshot` bridge in `cmd_watch`, add `--render-tui` to `build_launch_plan`'s `watch_argv`, update `test_wheel_and_onboarding.py:275`. |
| **Wave 2** | `worker-tests` | `tests/test_tui.py` | Write comprehensive unit, safety, lifecycle, layout, animation, signal, and non-TTY tests covering `I-TUI-1` through `I-TUI-6`; run full suite + offline build test. |
| **Wave 2** | `challenger` *(distinct vendor)* | Read-only review | Adversarially test: (a) untrusted ANSI/CSI/OSC/newline injection in every field, (b) `poll_fn` call count vs. animation ticks, (c) tiny terminal sizes (`20x6`, `40x12`, `60x20`, `120x40`), (d) `SIGTERM`/`SIGHUP`/`SIGTSTP`/`SIGWINCH` restoration, (e) zero third-party imports, (f) regression check on all 24 existing watch tests. |

---

## 6. Verification & Acceptance Checklist

Every item must be `REPLAY_VERIFIED` before `asw finish`:

1. **TUI unit & invariant suite:**
   `uv run pytest tests/test_tui.py`
   - Asserts `I-TUI-1`: 10 animation frames advance icons (`frame_idx` 0..9) while `poll_fn` is called once.
   - Asserts `I-TUI-2`: when `has_running=False` or `paused=True` or `ASW_NO_ANIM=1`, loop does not emit animation redraws between poll intervals.
   - Asserts `I-TUI-3`: env secrets, held-out bundle paths, `\x1b[2J`, `\x1b]0;title\x07`, `\r`, `\n`, and wide CJK glyphs in mission ID / objective / role / model / event / error never leak unredacted and never exceed `width` columns or `height` rows.
   - Asserts `I-TUI-4`: standby -> active -> finished (holding finished view after `current` clears, showing `publishing` before `result.json` appears) -> next mission auto-switch -> `m` pin locks mission; `ledger.db` bytes remain unchanged.
   - Asserts `I-TUI-5`: interactive TTY emits `\x1b[?1049h` + `\x1b[?25l` on entry and `\x1b[?25h` + `\x1b[?1049l` + termios restore on `q`, `KeyboardInterrupt`, `SIGTERM`, and `SIGTSTP`/`SIGCONT`.
   - Asserts `I-TUI-6`: `--render-tui --once` and non-TTY stdout emit zero `\x1b[?1049h`, do not touch `termios`, and include `"asw watch: waiting"` when no ledger exists.
   - Asserts all 6 roles (`lead`, `worker`, `scout`, `challenger`, `reviewer`, `judge`) map to distinct ANSI colors, distinct 3-cell static icons, and 4-frame animations in both Unicode and ASCII modes, and `NO_COLOR=1` strips all ANSI escape sequences.
2. **Existing watch, launcher, and packaging suites:**
   `uv run pytest tests/test_watch_layout.py tests/test_watch_safety.py tests/test_homebrew_paths.py tests/test_launcher_modes.py tests/test_squad_location.py tests/test_wheel_and_onboarding.py tests/test_offline_build.py`
3. **Full test suite:**
   `uv run pytest`
4. **CLI smoke check:**
   `uv run asw watch --render-tui --once --squad-dir /tmp/nonexistent-asw-check` exits `0` and prints a clean waiting frame containing `asw watch: waiting`.
