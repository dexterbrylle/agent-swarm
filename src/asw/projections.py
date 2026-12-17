"""The files derived from a mission's ledger: ``result.json``, ``resume.md`` and ``decisions.tsv``.

The committed ledger is the source of truth and these files follow it. ``publish`` never runs inside
a ledger transaction, so it cannot show an event that was rolled back. It takes a file lock per
mission and reads the ledger only after it holds it: whoever writes last has read last, so an older
snapshot never replaces a newer one. Each file is replaced atomically. A publish that fails or is
interrupted loses nothing: the next ``asw finish``, ``asw decide`` or ``asw status --write-resume``
writes the files again from the ledger.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from asw.evidence import claim_coverage
from asw.fsutil import ledger_path, open_lock, private_mkdir
from asw.schema import MissionState
from asw.spawn import mission_state
from asw.store import LedgerStore, validate_mission_id, write_decisions_tsv, write_result_json, write_resume_md

LOCK_NAME = ".projections.lock"


@contextmanager
def _publishing(directory: Path) -> Iterator[None]:
    private_mkdir(directory)
    fd = open_lock(directory / LOCK_NAME)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # released with the descriptor, even if this process is killed
        yield
    finally:
        os.close(fd)


def publish(store: LedgerStore, mission_id: str, *, resume: bool = True) -> tuple[MissionState, dict[str, Any]]:
    """Write the mission's files from the committed ledger; return the state and coverage they show.

    ``decisions.tsv`` is written once there is a decision or the mission is finished, ``resume.md``
    when ``resume`` is set or the mission is finished, ``result.json`` only when it is finished.
    """
    directory = ledger_path(store.squad_dir, validate_mission_id(mission_id))
    with _publishing(directory):
        events = store.events(mission_id)
        state, coverage = mission_state(events), claim_coverage(events)
        finished = state.status != "ACTIVE"
        if finished:
            write_result_json(state, directory / "result.json", coverage)
        if finished or resume:
            write_resume_md(state, directory / "resume.md", coverage)
        if finished or state.decisions:
            write_decisions_tsv(state, directory / "decisions.tsv")
    return state, coverage
