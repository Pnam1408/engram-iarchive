from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import UUID

from engram.infrastructure.generation_buffer import LocalGenerationBuffer
from engram.processing.artifacts import EncryptedChunk

CRASH_EXIT_CODE = 86

def main() -> None:
    root = Path(sys.argv[1])
    generation_id = sys.argv[2]
    crash_point = sys.argv[3]
    object_id = "subprocess-crash-object"
    chunk_id = str(UUID("a5d2a3d4-3e6f-4e5a-9a7b-8c9d0e1f2a3b"))

    buffer = LocalGenerationBuffer(root, generation_id)
    chunk = EncryptedChunk(
        object_id=object_id,
        chunk_id=chunk_id,
        algorithm="AES-256-GCM",
        key_id="subprocess-test-key",
        nonce=b"0123456789ab",
        ciphertext=b"subprocess-crash-test-ciphertext",
        plaintext_size=32,
        plaintext_sha256="0" * 64,
        aad_version=2,
    )

    if crash_point == "after_payload_fsync":
        original = buffer._append_payload_bytes
        def crash_after_payload(data: bytes) -> None:
            original(data)
            os._exit(CRASH_EXIT_CODE)
        buffer._append_payload_bytes = crash_after_payload

    elif crash_point == "during_journal_write":
        def crash_during_journal(_records) -> None:
            fd = os.open(buffer.journal_path, os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, b'{"journal_version":1,"entry_type":"BATCH_COMMIT"')
                os.fsync(fd)
            finally:
                os.close(fd)
            os._exit(CRASH_EXIT_CODE)
        buffer._journal.append_batch_commit = crash_during_journal

    elif crash_point == "after_journal_fsync":
        original = buffer._journal.append_batch_commit
        def crash_after_journal(records):
            original(records)
            os._exit(CRASH_EXIT_CODE)
        buffer._journal.append_batch_commit = crash_after_journal

    elif crash_point == "after_sqlite_commit":
        original = buffer._index.apply_batch
        def crash_after_sqlite(records):
            original(records)
            os._exit(CRASH_EXIT_CODE)
        buffer._index.apply_batch = crash_after_sqlite

    else:
        raise ValueError(f"unknown crash point: {crash_point}")

    buffer.append_batch((chunk,))
    raise AssertionError("crash hook was not reached")

if __name__ == "__main__":
    main()
