"""Signal dispositions for child processes in signal tests: ``preexec_fn=reset_signals``."""

import signal

_DEFAULT_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGTSTP)


def reset_signals() -> None:
    # A non-job-control POSIX shell runs `cmd &` with SIGINT/SIGQUIT ignored; restore defaults for children.
    for sig in _DEFAULT_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)
