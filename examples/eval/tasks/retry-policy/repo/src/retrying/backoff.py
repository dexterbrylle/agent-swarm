"""Backoff delays.

``delays(policy)`` returns the ``policy.retries`` sleeps that go between the calls, in order: the i-th
(counting from 0) is ``policy.base_s * policy.factor ** i``, capped at ``policy.cap_s``.
"""

from __future__ import annotations


def delays(policy) -> list[float]:
    out = []
    delay = policy.base_s
    for _ in range(policy.retries):
        delay *= policy.factor
        out.append(min(delay, policy.cap_s))
    return out
