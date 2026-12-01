from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from core.runtime_process_lock import RuntimeProcessLock

PORTABILITY_VERSION = 1
RESTORE_JOURNAL_VERSION = 1
PORTABLE_FILES = (
    "operation-memory.json",
    "operational-safety.json",
    "execution-ledger.json",
    "execution-lifecycle.json",
    "automation-lifecycle.json",
    "runtime-checkpoint.json",
    "ecosystem-state.sqlite",
    "decision-memory.sqlite",
    "security-audit.sqlite",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    with temporary.open("wb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_directory(path.parent)


@contextmanager
def _restore_lock(runtime: Path) -> Iterator[None]:
    lock_path = runtime.parent / ".controlador-runtime-restore.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sqlite_snapshot(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    source_db = sqlite3.connect(source)
    target_db = sqlite3.connect(target)
    try:
        with target_db:
            source_db.backup(target_db)
    finally:
        target_db.close()
        source_db.close()


def _copy_state(source: Path, target: Path) -> None:
    if source.suffix.lower() == ".sqlite":
        _sqlite_snapshot(source, target)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _create_backup_unlocked(runtime_dir: str | Path, output_file: str | Path) -> dict[str, Any]:
    runtime = Path(runtime_dir).resolve()
    output = Path(output_file).resolve()
    if not runtime.is_dir():
        raise FileNotFoundError(f"runtime directory not found: {runtime}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="controlador-portability-") as tmp:
        stage = Path(tmp)
        staged = []
        for name in PORTABLE_FILES:
            source = runtime / name
            if source.is_symlink():
                raise ValueError(f"runtime state must not be a symlink: {name}")
            if source.is_file():
                dest = stage / name
                _copy_state(source, dest)
                staged.append((name, dest))
        manifest = {
            "format": "controlador-runtime-portable",
            "version": PORTABILITY_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "runtime_identity": "portable-runtime-state",
            "machine_specific_configuration": "excluded",
            "secrets": "excluded",
            "files": [
                {"path": name, "sha256": _sha256(path), "size": path.stat().st_size}
                for name, path in staged
            ],
        }
        (stage / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temporary = output.with_suffix(output.suffix + ".tmp")
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(stage / "manifest.json", "manifest.json")
                for name, path in staged:
                    archive.write(path, name)
            with temporary.open("r+b") as handle:
                os.fsync(handle.fileno())
            os.replace(temporary, output)
            _fsync_directory(output.parent)
        finally:
            if temporary.exists():
                temporary.unlink()
    return manifest | {"backup": str(output)}



def create_backup(runtime_dir: str | Path, output_file: str | Path) -> dict[str, Any]:
    """Create a consistent runtime snapshot while excluding the live application."""
    runtime = Path(runtime_dir).expanduser()
    if runtime.is_symlink():
        raise ValueError("runtime directory must not be a symlink")
    if not runtime.is_dir():
        raise FileNotFoundError(f"runtime directory not found: {runtime}")
    runtime = runtime.resolve()
    # JSON state and SQLite files must belong to one quiescent point in time.
    # SQLite's online backup API alone cannot make the other runtime files
    # mutually consistent with it, so backup is deliberately offline.
    with RuntimeProcessLock(runtime / "controlador-runtime.lock"):
        return _create_backup_unlocked(runtime, output_file)


def _safe_member(name: str) -> str:
    candidate = PurePosixPath(name)
    if candidate.is_absolute() or ".." in candidate.parts or len(candidate.parts) != 1:
        raise ValueError("backup contains an unsafe path")
    if candidate.name not in PORTABLE_FILES:
        raise ValueError(f"backup contains an unsupported file: {name}")
    return candidate.name


def verify_backup(backup_file: str | Path) -> dict[str, Any]:
    with zipfile.ZipFile(backup_file, "r") as archive:
        names = archive.namelist()
        if names.count("manifest.json") != 1:
            raise ValueError("backup manifest is missing or duplicated")
        member_names = [name for name in names if name != "manifest.json"]
        if len(member_names) != len(set(member_names)):
            raise ValueError("backup contains duplicate members")
        try:
            manifest = json.loads(archive.read("manifest.json"))
        except (KeyError, json.JSONDecodeError) as exc:
            raise ValueError("backup manifest is invalid") from exc
        if not isinstance(manifest, dict):
            raise ValueError("backup manifest is invalid")
        if (
            manifest.get("format") != "controlador-runtime-portable"
            or manifest.get("version") != PORTABILITY_VERSION
        ):
            raise ValueError("unsupported backup format or version")
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise ValueError("backup manifest files are invalid")
        expected = {}
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"path", "sha256", "size"}:
                raise ValueError("backup manifest entry is invalid")
            if not isinstance(item["path"], str):
                raise ValueError("backup manifest entry is invalid")
            name = _safe_member(item["path"])
            digest = item["sha256"]
            size = item["size"]
            if (
                name in expected
                or not isinstance(digest, str)
                or len(digest) != 64
                or any(char not in "0123456789abcdefABCDEF" for char in digest)
                or not isinstance(size, int)
                or isinstance(size, bool)
                or size < 0
            ):
                raise ValueError("backup manifest entry is invalid")
            expected[name] = (digest, size)
        if set(member_names) != set(expected):
            raise ValueError("backup contents do not match manifest")
        for member, (digest, size) in expected.items():
            data = archive.read(member)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"backup integrity failure: {member}")
    return manifest


def _read_journal(path: Path) -> dict[str, Any]:
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"restore journal is unreadable; manual inspection required: {path}") from exc
    if (
        not isinstance(journal, dict)
        or journal.get("format") != "controlador-runtime-restore-journal"
        or journal.get("version") != RESTORE_JOURNAL_VERSION
        or not isinstance(journal.get("runtime_dir"), str)
        or not isinstance(journal.get("files"), list)
        or journal.get("state") not in {"PREPARED", "APPLYING", "ROLLING_BACK", "COMMITTED"}
    ):
        raise RuntimeError(f"restore journal is invalid; manual inspection required: {path}")
    for item in journal["files"]:
        if not isinstance(item, dict) or set(item) != {
            "path", "existed", "original_sha256", "restored_sha256", "state"
        }:
            raise RuntimeError(f"restore journal entry is invalid; manual inspection required: {path}")
        try:
            _safe_member(item["path"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"restore journal entry is invalid; manual inspection required: {path}") from exc
        if (
            not isinstance(item["existed"], bool)
            or item["state"] not in {"STAGED", "INSTALLED"}
            or not isinstance(item["restored_sha256"], str)
            or len(item["restored_sha256"]) != 64
            or any(ch not in "0123456789abcdefABCDEF" for ch in item["restored_sha256"])
            or (
                item["original_sha256"] is not None
                and (
                    not isinstance(item["original_sha256"], str)
                    or len(item["original_sha256"]) != 64
                    or any(ch not in "0123456789abcdefABCDEF" for ch in item["original_sha256"])
                )
            )
            or (item["existed"] != (item["original_sha256"] is not None))
        ):
            raise RuntimeError(f"restore journal entry is invalid; manual inspection required: {path}")
    return journal



def _transaction_journal_path(transaction_dir: Path) -> Path:
    if transaction_dir.is_symlink() or not transaction_dir.is_dir():
        raise RuntimeError(
            f"restore transaction path is not a regular directory; manual inspection required: {transaction_dir}"
        )
    journal_path = transaction_dir / "journal.json"
    if journal_path.is_symlink() or not journal_path.is_file():
        # The transaction directory is created before staging and its journal is
        # committed before the first target replacement. Missing journal state
        # is ambiguous after filesystem/metadata failure; never silently skip it.
        raise RuntimeError(
            f"orphaned restore transaction without a valid journal; manual inspection required: {transaction_dir}"
        )
    return journal_path

def _recover_transaction(transaction_dir: Path, runtime: Path) -> dict[str, Any]:
    journal_path = transaction_dir / "journal.json"
    journal = _read_journal(journal_path)
    if Path(journal["runtime_dir"]) != runtime:
        raise RuntimeError(f"restore journal runtime mismatch: {journal_path}")
    if journal["state"] == "COMMITTED":
        shutil.rmtree(transaction_dir)
        return {"recovered": True, "action": "finalized-committed"}
    journal["state"] = "ROLLING_BACK"
    _atomic_json(journal_path, journal)
    conflicts = []
    for item in reversed(journal["files"]):
        name = _safe_member(item["path"])
        target = runtime / name
        backup = transaction_dir / "rollback" / name
        expected_old = item["original_sha256"]
        expected_new = item["restored_sha256"]
        existed = item["existed"]
        if target.is_symlink():
            conflicts.append(f"{name}: target became a symlink")
            continue
        current = _sha256(target) if target.is_file() else None
        backup_hash = _sha256(backup) if backup.is_file() else None
        if existed:
            if current == expected_old:
                continue
            if backup_hash != expected_old:
                conflicts.append(f"{name}: original backup missing or changed")
                continue
            if current != expected_new:
                conflicts.append(f"{name}: target changed externally")
                continue
            os.replace(backup, target)
            _fsync_directory(runtime)
        else:
            if current is None:
                continue
            if current != expected_new:
                conflicts.append(f"{name}: target changed externally")
                continue
            target.unlink()
            _fsync_directory(runtime)
    if conflicts:
        raise RuntimeError(
            "restore recovery stopped safely; external changes or damaged recovery data detected: "
            + "; ".join(conflicts)
        )
    shutil.rmtree(transaction_dir)
    return {"recovered": True, "action": "rolled-back"}


def _runtime_restore_transaction_prefix(runtime: Path) -> str:
    identity = hashlib.sha256(str(runtime).encode("utf-8")).hexdigest()[:16]
    return f".controlador-restore-runtime-{identity}-"


def _runtime_restore_transactions(runtime: Path) -> list[Path]:
    # New transactions are scoped to a canonical runtime identity. Legacy
    # journaled transactions remain discoverable for backward compatibility.
    # Legacy orphan directories stay fail-closed because their owner is unknown.
    prefix = _runtime_restore_transaction_prefix(runtime)
    candidates = []
    for transaction_dir in runtime.parent.glob(".controlador-restore-*"):
        if transaction_dir.name.startswith(".controlador-restore-runtime-"):
            if transaction_dir.name.startswith(prefix):
                candidates.append(transaction_dir)
            continue
        candidates.append(transaction_dir)
    return sorted(candidates)


def recover_runtime_restore(runtime_dir: str | Path) -> list[dict[str, Any]]:
    requested = Path(runtime_dir).expanduser()
    if requested.is_symlink():
        raise ValueError("restore target directory must not be a symlink")
    runtime = requested.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    results = []
    with _restore_lock(runtime):
        for transaction_dir in _runtime_restore_transactions(runtime):
            journal_path = _transaction_journal_path(transaction_dir)
            journal = _read_journal(journal_path)
            if Path(journal["runtime_dir"]) == runtime:
                results.append(_recover_transaction(transaction_dir, runtime))
    return results


def restore_backup(
    backup_file: str | Path,
    runtime_dir: str | Path,
    *,
    replace: bool = False,
) -> dict[str, Any]:
    manifest = verify_backup(backup_file)
    requested_runtime = Path(runtime_dir).expanduser()
    if requested_runtime.is_symlink():
        raise ValueError("restore target directory must not be a symlink")
    runtime = requested_runtime.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    entries = [_safe_member(item["path"]) for item in manifest.get("files", [])]

    # Restoration is an offline maintenance operation: it must exclude the
    # live app process using the exact same lock file held for the runtime lifetime.
    with RuntimeProcessLock(runtime / "controlador-runtime.lock"):
        with _restore_lock(runtime):
            # A previous interrupted restore must be reconciled before a new one.
            for transaction_dir in _runtime_restore_transactions(runtime):
                journal_path = _transaction_journal_path(transaction_dir)
                journal = _read_journal(journal_path)
                if Path(journal["runtime_dir"]) == runtime:
                    _recover_transaction(transaction_dir, runtime)
    
            conflicts = []
            for name in entries:
                destination = runtime / name
                if destination.is_symlink():
                    raise ValueError(f"restore target must not be a symlink: {name}")
                if destination.exists():
                    if not destination.is_file():
                        raise ValueError(f"restore target is not a regular file: {name}")
                    conflicts.append(name)
            if not replace and conflicts:
                raise FileExistsError(
                    f"restore would overwrite existing state: {', '.join(conflicts)}"
                )
    
            transaction_dir = Path(tempfile.mkdtemp(prefix=_runtime_restore_transaction_prefix(runtime), dir=runtime.parent))
            stage_dir = transaction_dir / "stage"
            rollback_dir = transaction_dir / "rollback"
            stage_dir.mkdir()
            rollback_dir.mkdir()
            journal_files = []
            try:
                with zipfile.ZipFile(backup_file, "r") as archive:
                    for name in entries:
                        staged = stage_dir / name
                        with staged.open("wb") as handle:
                            handle.write(archive.read(name))
                            handle.flush()
                            os.fsync(handle.fileno())
                        target = runtime / name
                        existed = target.is_file()
                        original_hash = _sha256(target) if existed else None
                        backup = rollback_dir / name
                        if existed:
                            shutil.copy2(target, backup)
                            with backup.open("r+b") as handle:
                                os.fsync(handle.fileno())
                            if _sha256(backup) != original_hash:
                                raise RuntimeError(f"could not preserve a stable original copy: {name}")
                        journal_files.append({
                            "path": name,
                            "existed": existed,
                            "original_sha256": original_hash,
                            "restored_sha256": _sha256(staged),
                            "state": "STAGED",
                        })
                _fsync_directory(stage_dir)
                _fsync_directory(rollback_dir)
                journal = {
                    "format": "controlador-runtime-restore-journal",
                    "version": RESTORE_JOURNAL_VERSION,
                    "transaction_id": transaction_dir.name,
                    "runtime_dir": str(runtime),
                    "state": "PREPARED",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "files": journal_files,
                }
                _atomic_json(transaction_dir / "journal.json", journal)
                journal["state"] = "APPLYING"
                _atomic_json(transaction_dir / "journal.json", journal)
    
                for item in journal_files:
                    name = item["path"]
                    target = runtime / name
                    current = _sha256(target) if target.is_file() else None
                    if current != item["original_sha256"]:
                        raise RuntimeError(f"restore target changed after preparation: {name}")
                    os.replace(stage_dir / name, target)
                    _fsync_directory(runtime)
                    item["state"] = "INSTALLED"
                    _atomic_json(transaction_dir / "journal.json", journal)
    
                journal["state"] = "COMMITTED"
                _atomic_json(transaction_dir / "journal.json", journal)
                shutil.rmtree(transaction_dir)
            except Exception as install_error:
                if (transaction_dir / "journal.json").exists():
                    try:
                        _recover_transaction(transaction_dir, runtime)
                    except Exception as recovery_error:
                        raise RuntimeError(
                            f"restore failed and recovery remains pending at {transaction_dir}: {recovery_error}"
                        ) from install_error
                else:
                    shutil.rmtree(transaction_dir, ignore_errors=True)
                raise

    return {
        "restored": True,
        "runtime_dir": str(runtime),
        "files": entries,
        "machine_specific_configuration": "deployment-owned",
        "secrets": "deployment-owned",
        "rollback_on_install_error": True,
        "persistent_recovery_journal": True,
        "crash_recovery": "rollback-on-next-start",
        "crash_atomicity": False,
    }
