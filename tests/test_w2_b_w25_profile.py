"""W2.5: `asw spawn` applies the resolved role profile's harness override."""

import json
import sys
from pathlib import Path

import pytest

from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore


def run(capsys, *args):
    code = cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


# "coder-a" has its own table without a harness: only the explicit profile can select pi for it.
@pytest.mark.parametrize("role", ["coder-x", "coder-a"])
def test_spawn_uses_the_role_profile_harness(tmp_path, capsys, role):
    source = (Path(__file__).resolve().parents[1] / "src/asw/data/agentswarm.toml").read_text(encoding="utf-8")
    config = tmp_path / "agentswarm.toml"
    config.write_text(
        source.replace("[roles.worker]\n", '[roles.worker]\nharness = "pi"\n')
        + '\n[roles.coder-a]\nprovider_family = "anthropic"\n',
        encoding="utf-8",
    )
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert run(capsys, "init", *flags, "--objective", "o", "--done", "d")[0] == 0

    code, out = run(
        capsys, "spawn", *flags, "--role", role, "--role-profile", "worker", "--provider", "anthropic",
        "--config", str(config), "--slice", "s", "--work-dir", str(tmp_path),
        "--command-json", json.dumps([sys.executable, "-c", "pass"]),
    )

    assert code == 0, out
    [event] = [
        e for e in LedgerStore(tmp_path / "squad").events("m1") if e.event_type is EventType.WORKER_SPAWNING
    ]
    assert (event.payload["harness"], event.payload["provider_family"]) == ("pi", "anthropic")
