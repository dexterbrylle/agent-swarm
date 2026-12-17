"""Run one row's held-out tests against the source in the current directory."""

import os
import sys
from pathlib import Path

import pytest


class ReportScore:
    def pytest_terminal_summary(self, terminalreporter):
        passed = len(terminalreporter.stats.get("passed", []))
        terminalreporter.write_line(f"asw eval passed: {passed}")


if __name__ == "__main__":
    root = Path.cwd()
    tests = str(Path(sys.argv[1]).resolve())
    sys.path[:0] = [str(root / "src"), str(root)]
    sys.exit(pytest.main(
        ["-q", "-p", "no:cacheprovider", "--noconftest", "-c", os.devnull,
         "--rootdir", tests, "--confcutdir", tests, "--color=no", "--tb=short", *sys.argv[1:]],
        plugins=[ReportScore()],
    ))
