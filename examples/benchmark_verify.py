"""Time batch artifact verification. Run PYTHONPATH=src python examples/benchmark_verify.py."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path

from asw.cli import main
from asw.schema import EventType
from asw.store import LedgerStore


def measure(root: Path, count: int, cold: bool) -> float:
    store = LedgerStore.init(root)
    snapshot = root / "rows.json"
    snapshot.write_bytes(b'[{"value":1}]')
    digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    ids = [f"row-{n}" for n in range(count)]
    claims = [{"claim_id": key, "summary": key, "verdict": "INCONCLUSIVE"} for key in ids]
    store.append("bench", EventType.MISSION_INIT)
    store.append("bench", EventType.WORKER_COMPLETE, {
        "result": {"role": "reader", "status": "PASS", "summary": "query", "claims": claims},
    }, role="reader")
    argv = ["verify", "--squad-dir", str(root), "--mission-id", "bench", "--artifact-hash", digest,
            "--t0", "2025-01-01T00:00:00Z", "--t1", "2025-01-02T00:00:00Z"]
    for key in ids:
        argv.extend(["--claim", json.dumps({"role": "reader", "claim_id": key, "command": "SELECT 1",
                                           "artifact": str(snapshot)})])
    start = time.perf_counter()
    if cold:
        proc = subprocess.run([sys.executable, "-m", "asw.cli", *argv], stdout=subprocess.PIPE, text=True)
        code, stdout = proc.returncode, proc.stdout
    else:
        with redirect_stdout(io.StringIO()) as output:
            code = main(argv)
        stdout = output.getvalue()
    elapsed = time.perf_counter() - start
    assert code == 0 and json.loads(stdout)["ok"], stdout
    recorded = [e.payload for e in store.events("bench") if e.event_type is EventType.CLAIM_VERIFIED]
    assert [item["claim_id"] for item in recorded] == ids and all(item["verdict"] == "VERIFIED" for item in recorded)
    return elapsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claims", type=int, default=128)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--subprocess", action="store_true", help="include Python startup and CLI imports")
    parser.add_argument("--max-seconds", type=float, help="fail if median seconds exceed this threshold")
    args = parser.parse_args()
    if args.claims < 1 or args.runs < 1:
        parser.error("--claims and --runs must be positive")
    with tempfile.TemporaryDirectory() as tmp:
        times = [measure(Path(tmp) / str(n), args.claims, args.subprocess) for n in range(args.runs)]
    median = statistics.median(times)
    print(json.dumps({"mode": "subprocess" if args.subprocess else "in-process", "claims": args.claims,
                      "median_seconds": median, "samples_seconds": times}))
    if args.max_seconds is not None and median > args.max_seconds:
        raise SystemExit(1)
