"""Time the control-plane paths besides batch verification, with synthetic data only.

Run ``PYTHONPATH=src python examples/benchmark_control_plane.py``. Point ``PYTHONPATH`` at another
checkout's ``src`` to measure that revision with the same workloads. Setup is never timed.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from asw import cli, spawn
from asw.audit import audit_ledger
from asw.schema import EventType
from asw.store import LedgerStore, fold_events

REPLAY = {"command": "pytest -q", "mode": "REPLAY_VERIFIED", "exit_code": 0}


def claims(count: int, start: int = 0) -> list[dict[str, Any]]:
    return [{"claim_id": f"c{n}", "summary": "s", "verdict": "VERIFIED"} for n in range(start, start + count)]


def complete(role: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"result": {"role": role, "status": "PASS", "summary": "ok", "claims": rows,
                       "tokens_used": 10, "cost_usd": 0.01}}


def bulk(store: LedgerStore, mission: str, rows: list[tuple[EventType, dict[str, Any], str | None]]) -> None:
    with store.transaction() as tx:
        for kind, payload, role in rows:
            tx.append(mission, kind, payload, role)


def timed(run: Callable[[], Any]) -> float:
    start = time.perf_counter()
    run()
    return time.perf_counter() - start


def fold_workload(root: Path) -> float:
    store = LedgerStore.init(root)
    rows: list[Any] = [(EventType.MISSION_INIT, {"objective": "o"}, None)]
    for n in range(199):
        role = f"w{n}"
        rows += [(EventType.WORKER_SPAWNING, {}, role), (EventType.WORKER_RUNNING, {}, role),
                 (EventType.WORKER_COMPLETE, complete(role, claims(1)), role),
                 (EventType.CLAIM_VERIFIED, {"claim_id": "c0", "verdict": "VERIFIED", "evidence": REPLAY}, role)]
    rows += [(EventType.DECISION, {"what": "w"}, "lead")] * (1000 - len(rows))
    bulk(store, "m", rows)
    events = store.events("m")
    return timed(lambda: fold_events(events))


def audit_workload(root: Path) -> float:
    """Seven missions, 228 events and 311 claims: the shape of the historical ledgers."""
    store = LedgerStore.init(root)
    sizes, per_mission = (146, 32, 20, 12, 8, 6, 4), (252, 20, 15, 10, 8, 4, 2)
    for number, (size, total) in enumerate(zip(sizes, per_mission)):
        rows: list[Any] = [(EventType.MISSION_INIT, {"objective": "o"}, None)]
        workers = max(1, (size - 1) // 3)
        for n in range(workers):
            role, share = f"w{n}", total // workers + (n < total % workers)
            rows += [(EventType.WORKER_SPAWNING, {}, role), (EventType.WORKER_RUNNING, {}, role),
                     (EventType.WORKER_COMPLETE, complete(role, claims(share)), role)]
        rows += [(EventType.DECISION, {"what": "w"}, "lead")] * (size - len(rows))
        bulk(store, f"m{number}", rows)
    report: dict[str, Any] = {}
    elapsed = timed(lambda: report.update(audit_ledger(store.db_path, as_of="2026-12-17T12:00:00Z")))
    assert (report["totals"]["events"], report["totals"]["claims"]) == (228, 311)
    return elapsed


def watch_workload(root: Path) -> float:
    store = LedgerStore.init(root)
    bulk(store, "m", [(EventType.MISSION_INIT, {"objective": "o"}, None),
                      *[(EventType.DECISION, {"what": "w"}, "lead")] * 999])
    ticks = iter(range(50))

    def tick(_: float) -> None:
        if next(ticks, None) is None:
            raise KeyboardInterrupt

    with patch.object(cli.time, "sleep", tick):
        return timed(lambda: cli.main(["status", "--watch", "--squad-dir", str(root), "--mission-id", "m"]))


def pi_log(path: Path, frames: int = 40_000) -> None:
    """About 22 MiB of progress snapshots and one completed assistant message."""
    frame = json.dumps({"type": "message_update", "message": {"role": "assistant", "content": "x" * 500}},
                       separators=(",", ":")) + "\n"
    result = json.dumps({"role": "coder", "status": "PASS", "summary": "ok", "claims": []})
    last = json.dumps({"type": "message_end", "message": {"role": "assistant", "content": result,
                                                          "usage": {"input": 5, "cost": {"total": 0.1}}}},
                      separators=(",", ":")) + "\n"
    with path.open("w", encoding="utf-8") as out:
        for _ in range(frames):
            out.write(frame)
        out.write(last)


def pi_workload(root: Path) -> float:
    log = root / "pi.log"
    pi_log(log)
    store = LedgerStore.init(root / "squad")
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.WORKER_RUNNING, {"harness": "pi", "log_path": str(log)}, "coder")
    return timed(lambda: spawn.collect_worker_result(store, "m", "coder"))


def stream_workload(root: Path) -> float | None:
    """A worker writing the 22 MiB log through the output sanitizer, process start included."""
    try:
        from asw.logfilter import filter_command
    except ImportError:
        return None  # this revision writes the log directly
    source, log = root / "source.log", root / "out.log"
    pi_log(source)
    with log.open("wb") as out:
        elapsed = timed(lambda: subprocess.run(
            filter_command(["/bin/cat", str(source)]), stdout=out, check=True, env=dict(os.environ)))
    assert log.stat().st_size == source.stat().st_size
    return elapsed


def together(count: int, argv: list[str]) -> float:
    barrier = threading.Barrier(count + 1)

    def call() -> None:
        barrier.wait()
        cli.main(argv)

    threads = [threading.Thread(target=call) for _ in range(count)]
    for thread in threads:
        thread.start()
    barrier.wait()
    start = time.perf_counter()
    for thread in threads:
        thread.join()
    return time.perf_counter() - start


def collect_workload(root: Path) -> float:
    store = LedgerStore.init(root)
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "coder")
    result = root / "result.json"
    result.write_text(json.dumps(complete("coder", claims(5))["result"]), encoding="utf-8")
    elapsed = together(4, ["collect", "coder", "--squad-dir", str(root), "--mission-id", "m",
                           "--result-file", str(result)])
    assert sum(e.event_type is EventType.WORKER_COMPLETE for e in store.events("m")) == 1
    return elapsed


def finish_workload(root: Path) -> float:
    store = LedgerStore.init(root)
    store.append("m", EventType.MISSION_INIT)
    return together(4, ["finish", "--squad-dir", str(root), "--mission-id", "m"])


WORKLOADS: dict[str, Callable[[Path], float | None]] = {
    "fold_1000_events": fold_workload,
    "audit_228_events": audit_workload,
    "idle_watch_50_ticks": watch_workload,
    "pi_collect_22mib": pi_workload,
    "stream_sanitize_22mib": stream_workload,
    "collect_retries_4_threads": collect_workload,
    "finish_4_threads": finish_workload,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--only", choices=WORKLOADS, action="append")
    parser.add_argument("--dir", help="where temporary files go (default: the system temporary directory)")
    args = parser.parse_args()
    report = {}
    for name in args.only or WORKLOADS:
        samples = []
        for _ in range(args.samples):
            with tempfile.TemporaryDirectory(dir=args.dir) as root, redirect_stdout(io.StringIO()):
                elapsed = WORKLOADS[name](Path(root))
            if elapsed is not None:
                samples.append(elapsed * 1000)
        if samples:
            report[name] = {"median_ms": round(statistics.median(samples), 3), "min_ms": round(min(samples), 3),
                            "samples": len(samples)}
    json.dump(report, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
