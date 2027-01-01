"""Tests that /api/watch keeps UTC ISO 8601 event timestamps."""

from __future__ import annotations

import json
import threading
import urllib.request

from asw import web
from asw.schema import EventType
from asw.store import LedgerStore


def test_watch_api_events_keep_utc_iso_timestamp(tmp_path):
    stamp = "2026-12-19T07:00:05.123456Z"
    root = tmp_path / "squad"
    store = LedgerStore.init(root, clock=lambda: stamp)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Ship it", "done_predicate": "done"})

    # 1. Direct snapshot keeps ledger UTC ISO 8601 timestamp.
    snap = web.snapshot(root, "m1", None)
    assert snap["events"]
    assert snap["events"][0]["timestamp"] == stamp

    # 2. HTTP /api/watch returns the same UTC ISO 8601 timestamp even under non-UTC TZ.
    with web.Dashboard(root, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/watch?mission=m1",
                headers={"Authorization": f"Bearer {server.token}"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert data["events"][0]["timestamp"] == stamp
