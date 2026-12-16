from __future__ import annotations

import os
import subprocess
import sys
from uuid import uuid4

import pytest

from engram.infrastructure.generation_buffer import (
    GenerationBufferState,
    LocalGenerationBuffer,
)

from tests.infrastructure.generation_buffer.helpers import (
    generation_buffer_crash_worker,
)

CRASH_EXIT_CODE = 86
OBJECT_ID = "subprocess-crash-object"
CHUNK_ID = "a5d2a3d4-3e6f-4e5a-9a7b-8c9d0e1f2a3b"


def _run_crashing_worker(
    root, generation_id: str, crash_point: str
) -> subprocess.CompletedProcess:
    worker_path = generation_buffer_crash_worker.__file__
    env = os.environ.copy()
    # Preserve an existing src-layout PYTHONPATH; add the current working
    # directory so the helper module is importable from the repository root.
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(os.getcwd()), existing) if part
    )
    return subprocess.run(
        [
            sys.executable,
            worker_path,
            str(root),
            generation_id,
            crash_point,
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("crash_point", "expected_count", "expected_state"),
    [
        ("after_payload_fsync", 0, GenerationBufferState.OPEN),
        ("during_journal_write", 0, GenerationBufferState.OPEN),
        ("after_journal_fsync", 1, GenerationBufferState.OPEN),
        ("after_sqlite_commit", 1, GenerationBufferState.OPEN),
    ],
)
def test_subprocess_crash_recovery(
    tmp_path, crash_point, expected_count, expected_state
):
    generation_id = str(uuid4())
    result = _run_crashing_worker(tmp_path, generation_id, crash_point)

    assert result.returncode == CRASH_EXIT_CODE, (
        f"worker did not reach intentional crash point: "
        f"returncode={result.returncode}, stdout={result.stdout!r}, "
        f"stderr={result.stderr!r}"
    )

    # Reopen only after the child process has terminated. Startup should
    # detect the interrupted write and mark recovery as required.
    with LocalGenerationBuffer(tmp_path, generation_id) as buffer:
        if crash_point in {
            "after_payload_fsync",
            "during_journal_write",
        }:
            assert buffer.state == GenerationBufferState.RECOVERY_REQUIRED

        else:
            # Startup automatically reconciles SQLite from the journal.
            assert buffer.state == GenerationBufferState.OPEN

        removed_bytes = buffer.recover()
        assert removed_bytes >= 0
        assert buffer.state == expected_state
        assert buffer.get_snapshot().entry_count == expected_count

        record = buffer.get_record(OBJECT_ID, CHUNK_ID)
        if expected_count:
            assert record is not None
            payload = buffer.read_payload()
            assert len(payload.records) == 1
            assert payload.records[0].record_hash == record.record_hash
        else:
            assert record is None
            assert buffer.payload_path.stat().st_size == 0
            assert buffer.journal_path.read_bytes() == b""
