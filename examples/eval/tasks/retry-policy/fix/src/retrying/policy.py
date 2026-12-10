"""Retry policies.

``RetryPolicy(retries=3, base_s=0.1, factor=2.0, cap_s=5.0, retry_on=None)``:

- ``retries`` is how many times a failed call is tried again, so a call runs at most ``retries + 1``
  times; a negative value raises ``ValueError``.
- ``base_s``, ``factor`` and ``cap_s`` shape the backoff (see ``backoff.delays``).
- ``retry_on`` lists the exception classes worth retrying; ``None`` means ``TimeoutError`` and
  ``ConnectionError``.

``allow(exc_type)`` adds one more exception class to this policy only. Two policies never share state.
"""

from __future__ import annotations

DEFAULT_RETRY_ON = (TimeoutError, ConnectionError)


class RetryPolicy:
    def __init__(self, retries=3, base_s=0.1, factor=2.0, cap_s=5.0, retry_on=None):
        if retries < 0:
            raise ValueError("retries must not be negative")
        self.retries = retries
        self.base_s = base_s
        self.factor = factor
        self.cap_s = cap_s
        self.retry_on = list(retry_on if retry_on is not None else DEFAULT_RETRY_ON)

    def allow(self, exc_type):
        self.retry_on.append(exc_type)
