from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from core.runtime_portability import recover_runtime_restore
from core.test_runtime_portability import _write_interrupted_restore


def test_recovery_is_idempotent_if_process_dies_during_rollback(tmp_path: Path) -> None:
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={"operation-memory.json": "before"},
        restored={"operation-memory.json": "after"},
    )
    script = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path
        import core.runtime_portability as portability

        real_replace = portability.os.replace

        def replace_then_crash(source, destination):
            result = real_replace(source, destination)
            if Path(source).parent.name == "rollback":
                os._exit(79)
            return result

        portability.os.replace = replace_then_crash
        portability.recover_runtime_restore(Path(sys.argv[1]))
        raise SystemExit(5)
        """
    )
    process = subprocess.run(
        [sys.executable, "-c", script, str(runtime)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert process.returncode == 79
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "before"

    result = recover_runtime_restore(runtime)

    assert result == [{"recovered": True, "action": "rolled-back"}]
    assert not transaction.exists()
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "before"


def test_committed_transaction_cleanup_can_resume_after_process_crash(
    tmp_path: Path,
) -> None:
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={"operation-memory.json": "before"},
        restored={"operation-memory.json": "after"},
    )
    journal_path = transaction / "journal.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["state"] = "COMMITTED"
    journal_path.write_text(json.dumps(journal), encoding="utf-8")

    script = textwrap.dedent(
        """
        import os
        import shutil
        import sys
        from pathlib import Path
        from core.runtime_portability import recover_runtime_restore

        transaction = Path(sys.argv[2])
        real_rmtree = shutil.rmtree

        def remove_then_crash(path, *args, **kwargs):
            if Path(path) == transaction:
                os._exit(83)
            return real_rmtree(path, *args, **kwargs)

        shutil.rmtree = remove_then_crash
        recover_runtime_restore(Path(sys.argv[1]))
        raise SystemExit(5)
        """
    )
    process = subprocess.run(
        [sys.executable, "-c", script, str(runtime), str(transaction)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert process.returncode == 83
    assert transaction.exists()
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "after"

    result = recover_runtime_restore(runtime)

    assert result == [{"recovered": True, "action": "finalized-committed"}]
    assert not transaction.exists()
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "after"
