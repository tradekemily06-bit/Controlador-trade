from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from integration.postgres_backup_worker import (
    _acquire_exclusive_lock,
    _release_exclusive_lock,
)


class PostgresBackupWorkerLockTests(unittest.TestCase):
    def test_second_worker_cannot_acquire_live_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "worker.lock"
            first = _acquire_exclusive_lock(path)
            try:
                with self.assertRaises(RuntimeError):
                    _acquire_exclusive_lock(path)
            finally:
                _release_exclusive_lock(first)

            second = _acquire_exclusive_lock(path)
            _release_exclusive_lock(second)

    def test_lock_file_is_reusable_after_worker_exits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "worker.lock"
            first = _acquire_exclusive_lock(path)
            _release_exclusive_lock(first)
            self.assertTrue(path.exists())
            second = _acquire_exclusive_lock(path)
            _release_exclusive_lock(second)


if __name__ == "__main__":
    unittest.main()
