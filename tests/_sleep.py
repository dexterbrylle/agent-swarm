"""A scripted ``time.sleep`` for tests that drive the watch loop one sleep at a time."""

import time


def loop_sleep(tick, interval=1.0):
    """Run ``tick`` only for the loop's own sleep. ``subprocess.run(timeout=...)`` polls with ``time.sleep``
    too (the ledger's ``mount`` call on macOS), and on a busy machine would use up a scripted step."""
    real = time.sleep
    return lambda seconds: tick(seconds) if seconds == interval else real(seconds)
