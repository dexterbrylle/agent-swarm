"""Only offline eval rows may overlap. No vendor commands run here."""

import json
import sys
import threading
from pathlib import Path

import pytest


@pytest.mark.parametrize("fake", [True, False])
def test_eval_dispatch(fake, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "examples" / "eval"))
    import run_eval

    barrier = threading.Barrier(2, timeout=3)

    def row(task, provider, variant, run, fake):
        if fake:
            barrier.wait()
        else:
            assert threading.current_thread() is threading.main_thread()
        return dict(zip(run_eval.COLUMNS, (task.name, provider, variant, "0/6", 0, 0, 0)))

    monkeypatch.setattr(run_eval, "run_row", row)
    monkeypatch.setattr(run_eval.shutil, "which", lambda name: name)
    monkeypatch.setattr(sys, "argv", ["run_eval.py", "--fake" if fake else "--yes", "--out", str(tmp_path),
                                     "--tasks", "env-config", "--providers", "google,openai", "--variants", "single"])
    assert run_eval.main() == 0
    rows = json.loads((tmp_path / "results.json").read_text())
    assert [row["provider"] for row in rows] == ["google", "openai"]
