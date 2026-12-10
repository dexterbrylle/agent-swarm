"""Run a call under a retry policy.

``run(fn, policy, sleep=time.sleep)`` calls ``fn()`` and returns its result. When ``fn`` raises an
instance of one of ``policy.retry_on``, ``run`` sleeps the next delay from ``backoff.delays(policy)``
and calls ``fn`` again, up to ``policy.retries`` more times; after the last try the exception
propagates unchanged. Any other exception propagates at once, without a sleep.
"""

from __future__ import annotations

import time

from .backoff import delays


def run(fn, policy, sleep=time.sleep):
    waits = delays(policy)
    for attempt in range(policy.retries):
        try:
            return fn()
        except tuple(policy.retry_on):
            if attempt == policy.retries - 1:
                raise
            sleep(waits[attempt])
