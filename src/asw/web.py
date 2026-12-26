"""Loopback-only browser view over the same ledger and commands as the terminal."""

from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from asw import cli, tui
from asw.policy import build_worker_policy
from asw.redact import redact_output, redact_text, refuse_secret, sensitive_env_values
from asw.schema import EventType
from asw.store import DB_NAME, LedgerStore, utc_now, validate_mission_id, validate_role
from asw.watch_log import preview_line, worker_tail

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/web.css": ("web.css", "text/css"),
    "/web.js": ("web.js", "text/javascript"),
    "/scout.svg": ("scout.svg", "image/svg+xml"),
    "/geist.woff2": ("geist-latin-wght-normal.woff2", "font/woff2"),
}


def snapshot(root: Path, mission: str | None, selected: str | None) -> dict:
    """Project only display fields. Raw ledger payloads include paths, prompts and launch tokens."""
    if not (root / DB_NAME).is_file():
        return {"history": []}
    store = LedgerStore(root)
    history = store.recent_missions()
    if not history:
        return {"history": []}
    current = cli.read_current(root)
    requested = mission or (current if current in history else history[0])
    events = store.status_events(validate_mission_id(requested))
    state = cli.mission_state(events)
    now = utc_now()
    spellings = cli.held_out_redactions(state, events)
    values = (*sensitive_env_values(), *spellings)

    def clean(value: Any) -> str:
        return cli.redact_held_out(redact_output(str(value), values), spellings)

    view = tui.build_snapshot(
        state, now, cli.replayed_claims(events), spellings=spellings, events=events,
        result_path=root / requested / "result.json", needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )
    result = asdict(view)
    del result["result_path"]
    result["history"] = [clean(mid) for mid in history]
    result["done"] = clean(state.done_predicate)
    result["checks"] = [{"id": clean(c["id"]), "item": clean(c["item"]), "resolved": bool(c.get("resolved"))}
                        for c in state.checklist]
    result["next_action"] = "Mission finished" if view.mode == "finished" else view.next_action.removeprefix("Next: ")
    start = events[0].timestamp
    end = now
    stops = {}
    for event in events:
        if event.event_type == EventType.MISSION_FINISH:
            end = event.timestamp
        elif event.event_type == EventType.WORKER_SPAWNING:
            stops.pop(event.role, None)
        elif event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            stops.setdefault(event.role, event.timestamp)
    result["seconds"] = cli._age_seconds(start, end) or 0
    for row in result["workers"]:
        role = row.pop("key")
        worker = state.workers[role]
        details = worker.get("details", {})
        row.update(
            began=cli._age_seconds(start, worker.get("spawned_at")) or 0,
            ended=cli._age_seconds(start, stops.get(role, end)) or 0,
            harness=clean(details.get("harness", "")),
            branch=clean(details.get("branch", "")),
            verdict=clean(worker.get("result_status", "")),
            summary=clean(worker.get("blocked_reason") or worker.get("summary") or
                          (worker["fail_reasons"][-1] if row["state"] == "failed" and worker["fail_reasons"] else "")),
        )
    if view.workers:
        focus = next((w for w in view.workers if w.name == selected), None)
        focus = focus or next((w for w in view.workers if w.animating), view.workers[0])
        lines = worker_tail(root, requested, focus.key, state.workers[focus.key].get("details", {}), spellings)
        result["selected"] = focus.name
        result["output"] = [preview_line(line) for line in lines]
    return result


def launch_options() -> list[dict]:
    config = cli._config(cli._start_config_path(None, cli.git_toplevel(Path.cwd())))
    options = []
    for profile, settings in config.get("roles", {}).items():
        if profile == "lead":
            continue
        providers = [settings.get("provider_family"), *settings.get("models", {})]
        for family in dict.fromkeys(filter(None, providers)):
            policy = build_worker_policy(profile, "codebase_readonly", family, config=config)
            if not policy.read_only:
                raise ValueError("codebase_readonly must be read-only")
            options.append(dict(profile=profile, harness=policy.harness, provider=policy.provider_family,
                                model=policy.model, effort=policy.effort, installed=bool(shutil.which(policy.harness))))
    return options


def _command(root: Path, mission: str, command: str, *args: str) -> list[str]:
    return [sys.executable, "-m", "asw.cli", command, "--squad-dir", str(root), "--mission-id", mission, *args]


def _run(argv: list[str]) -> None:
    proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if proc.returncode:
        try:
            reason = json.loads(proc.stdout)["message"]
        except (KeyError, ValueError, TypeError):
            reason = f"asw {argv[3]} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))


def _field(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"Enter a valid {key}.")
    refuse_secret(key, value)
    return value.strip()


def launch(root: Path, data: dict) -> dict:
    """Validate the entire team before start. Pass only explicit native CLI options."""
    objective, done = _field(data, "objective"), _field(data, "done")
    workers = data.get("workers")
    if not isinstance(workers, list) or not 1 <= len(workers) <= 20:
        raise ValueError("Choose 1 to 20 workers.")
    options = {(o["profile"], o["provider"]) for o in launch_options() if o["installed"]}
    roles, authors, reviewers = set(), set(), set()
    commands = []
    checks = []
    for worker in workers:
        if not isinstance(worker, dict) or type(worker.get("write")) is not bool:
            raise ValueError("Invalid worker settings.")
        role = validate_role(_field(worker, "role"))
        task, profile = _field(worker, "task"), _field(worker, "profile")
        if role.casefold() in roles or role.casefold() in cli.RESERVED_WORKTREE_ROLES:
            raise ValueError(f"Choose a unique, non-reserved role for {role}.")
        roles.add(role.casefold())
        provider = _field(worker, "provider")
        if (profile, provider) not in options:
            raise ValueError(f"Check the configuration and installed CLI for {profile}.")
        review = cli._reviewer_like(role) or cli._reviewer_like(profile)
        (reviewers if review else authors).add(provider)
        if authors & reviewers:
            raise ValueError("Reviewers and authors must use different providers.")
        flags = ["--role-profile", profile, "--provider", provider, "--dispatch", "headless"]
        if worker["write"]:
            flags.append("--write")
        commands.append((role, [*flags, "--", role, task]))
        checks.extend(["--check", json.dumps({"id": role, "item": task})])
    writing = any(w["write"] for w in workers)
    if writing and not cli.git_toplevel(Path.cwd()):
        raise ValueError("Run the dashboard in a Git repository to use write access.")
    mission = f"web-{cli.mission_slug(objective) or 'mission'}-{secrets.token_hex(4)}"
    _run(_command(root, mission, "start", "--done=" + done, "--playbook",
                  "implement" if writing else "investigate", *checks, "--", objective))
    errors = []
    for role, args in commands:
        try:
            _run(_command(root, mission, "spawn", *args))
            # Collectors survive closing the page or stopping the dashboard.
            collector = subprocess.Popen(_command(root, mission, "collect", role), start_new_session=True,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            threading.Thread(target=collector.wait, daemon=True).start()
        except (ValueError, OSError) as exc:
            errors.append(f"{role}: {redact_text(str(exc))}")
    return {"mission": mission, "errors": errors}


class Dashboard(ThreadingHTTPServer):
    def __init__(self, root: Path, mission: str | None, interval: float):
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.root, self.mission, self.interval = root, mission, interval
        self.launch_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server: Dashboard
    timeout = 10

    def log_message(self, *args):
        pass  # Never log URLs or request bodies.

    def send_body(self, code, data, mime="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.route(post=False)

    def do_POST(self):
        self.route(post=True)

    def route(self, *, post: bool):
        server = self.server
        if self.headers.get("Host") != server.origin[7:]:
            return self.send_body(403, {"error": "Invalid host."})
        url = urlsplit(self.path)
        if not post and url.path in ASSETS:
            name, mime = ASSETS[url.path]
            return self.send_body(200, files("asw").joinpath("data", "web", name).read_bytes(), mime)
        auth = self.headers.get("Authorization", "")
        if not secrets.compare_digest(auth.encode(), f"Bearer {server.token}".encode()) or (
            post and self.headers.get("Origin") != server.origin
        ):
            return self.send_body(403, {"error": "Open the private URL printed by asw watch --web."})
        try:
            if not post and url.path == "/api/setup":
                return self.send_body(200, dict(project=redact_text(Path.cwd().name), mission=redact_text(server.mission or ""),
                                                interval=server.interval))
            if not post and url.path == "/api/options":
                return self.send_body(200, cli.redact_data(launch_options())[0])
            if not post and url.path == "/api/watch":
                params = parse_qs(url.query)
                return self.send_body(200, snapshot(server.root, params.get("mission", [None])[0],
                                                    params.get("role", [None])[0]))
            if post and url.path == "/api/start":
                size = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 65536:
                    raise ValueError("Send a JSON launch plan up to 64 KiB.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Invalid plan.")
                if not server.launch_lock.acquire(blocking=False):
                    return self.send_body(409, {"error": "A launch is already in progress."})
                try:
                    result = launch(server.root, data)
                finally:
                    server.launch_lock.release()
                return self.send_body(201, result)
            self.send_body(404, {"error": "Unknown route."})
        except (ValueError, OSError, sqlite3.Error, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            message = redact_text(str(exc)) if url.path != "/api/watch" else "Cannot read this mission. Check asw status."
            self.send_body(400, {"error": message})



def serve(root: Path, mission: str | None, interval: float) -> int:
    with Dashboard(root, mission, interval) as server:
        print(f"Open {server.origin}/#{server.token}\nKeep this URL private. Press Ctrl+C to stop serving.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
