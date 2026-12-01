from pathlib import Path
import sqlite3, zipfile, pytest
from core.runtime_portability import create_backup, recover_runtime_restore, restore_backup, verify_backup
def test_backup_round_trip(tmp_path:Path):
    runtime=tmp_path/"runtime"; runtime.mkdir()
    (runtime/"operation-memory.json").write_text('{"x":1}',encoding="utf-8")
    db=runtime/"decision-memory.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("create table decisions(id text primary key)"); con.execute("insert into decisions values ('d1')")
    backup=tmp_path/"state.zip"; manifest=create_backup(runtime,backup)
    assert "decision-memory.sqlite" in [x["path"] for x in manifest["files"]]
    verify_backup(backup); restored=tmp_path/"restored"; restore_result=restore_backup(backup,restored)
    assert restore_result["restored"] is True
    assert (restored/"operation-memory.json").read_text(encoding="utf-8")=='{"x":1}'
    with sqlite3.connect(restored/"decision-memory.sqlite") as con:
        assert con.execute("select id from decisions").fetchone() == ("d1",)
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert restore_result["crash_atomicity"] is False
def test_restore_refuses_overwrite(tmp_path:Path):
    runtime=tmp_path/"runtime"; runtime.mkdir(); (runtime/"operation-memory.json").write_text("1")
    backup=tmp_path/"state.zip"; create_backup(runtime,backup); (runtime/"operation-memory.json").write_text("2")
    with pytest.raises(FileExistsError): restore_backup(backup,runtime)
def test_backup_rejects_unsafe_member(tmp_path:Path):
    bad=tmp_path/"bad.zip"
    with zipfile.ZipFile(bad,"w") as z:
        z.writestr("manifest.json",'{"format":"controlador-runtime-portable","version":1,"files":[{"path":"operation-memory.json","sha256":"x"}]}'); z.writestr("../evil","x")
    with pytest.raises(ValueError): verify_backup(bad)
def test_backup_rejects_manifest_missing_archive_member(tmp_path: Path):
    bad = tmp_path / "missing.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("manifest.json", '{"format":"controlador-runtime-portable","version":1,"files":[{"path":"operation-memory.json","sha256":"' + "0" * 64 + '","size":1}]}')
    with pytest.raises(ValueError, match="contents do not match manifest"): verify_backup(bad)
def test_backup_rejects_unlisted_archive_member(tmp_path: Path):
    bad = tmp_path / "extra.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("manifest.json", '{"format":"controlador-runtime-portable","version":1,"files":[]}')
        z.writestr("operation-memory.json", "x")
    with pytest.raises(ValueError, match="contents do not match manifest"): verify_backup(bad)
def test_restore_checks_all_conflicts_before_replacing_anything(tmp_path: Path):
    source = tmp_path / "source"; source.mkdir()
    (source / "operation-memory.json").write_text("new", encoding="utf-8")
    (source / "operational-safety.json").write_text("new-safety", encoding="utf-8")
    backup = tmp_path / "state.zip"; create_backup(source, backup)
    target = tmp_path / "target"; target.mkdir()
    (target / "operational-safety.json").write_text("existing", encoding="utf-8")
    with pytest.raises(FileExistsError): restore_backup(backup, target)
    assert not (target / "operation-memory.json").exists()
    assert (target / "operational-safety.json").read_text(encoding="utf-8") == "existing"


def test_backup_rejects_non_object_manifest(tmp_path: Path):
    bad = tmp_path / "manifest-list.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", "[]")
    with pytest.raises(ValueError, match="manifest is invalid"):
        verify_backup(bad)


def test_backup_rejects_boolean_file_size(tmp_path: Path):
    bad = tmp_path / "boolean-size.zip"
    manifest = (
        '{"format":"controlador-runtime-portable","version":1,"files":['
        '{"path":"operation-memory.json","sha256":"' + "0" * 64 + '","size":true}]}'
    )
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("operation-memory.json", "x")
    with pytest.raises(ValueError, match="manifest entry is invalid"):
        verify_backup(bad)


def test_backup_rejects_duplicate_archive_members(tmp_path: Path):
    bad = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", '{"format":"controlador-runtime-portable","version":1,"files":[]}')
        archive.writestr("operation-memory.json", "x")
        with pytest.warns(UserWarning):
            archive.writestr("operation-memory.json", "x")
    with pytest.raises(ValueError, match="duplicate members"):
        verify_backup(bad)


def test_backup_rejects_duplicate_manifest(tmp_path: Path):
    bad = tmp_path / "duplicate-manifest.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("manifest.json", '{"format":"controlador-runtime-portable","version":1,"files":[]}')
        with pytest.warns(UserWarning):
            archive.writestr("manifest.json", '{"format":"controlador-runtime-portable","version":1,"files":[]}')
    with pytest.raises(ValueError, match="manifest is missing or duplicated"):
        verify_backup(bad)



def test_restore_rolls_back_every_file_when_install_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import core.runtime_portability as portability

    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("new-memory", encoding="utf-8")
    (source / "operational-safety.json").write_text("new-safety", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    target = tmp_path / "target"
    target.mkdir()
    (target / "operation-memory.json").write_text("old-memory", encoding="utf-8")
    (target / "operational-safety.json").write_text("old-safety", encoding="utf-8")

    real_replace = portability.os.replace

    def fail_during_second_install(src, dst):
        source = Path(src)
        if source.parent.name == "stage" and source.name == "operational-safety.json":
            raise OSError("simulated install failure")
        return real_replace(src, dst)

    monkeypatch.setattr(portability.os, "replace", fail_during_second_install)

    with pytest.raises(OSError, match="simulated install failure"):
        restore_backup(backup, target, replace=True)

    assert (target / "operation-memory.json").read_text(encoding="utf-8") == "old-memory"
    assert (target / "operational-safety.json").read_text(encoding="utf-8") == "old-safety"
    assert not list(tmp_path.glob(".controlador-restore-*"))


def test_restore_rejects_directory_as_file_target(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("new", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    target = tmp_path / "target"
    target.mkdir()
    (target / "operation-memory.json").mkdir()

    with pytest.raises(ValueError, match="not a regular file"):
        restore_backup(backup, target, replace=True)



def _write_interrupted_restore(
    tmp_path: Path, *, original: dict[str, str], restored: dict[str, str]
) -> tuple[Path, Path]:
    import hashlib
    import json
    import shutil

    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    transaction = tmp_path / ".controlador-restore-interrupted"
    (transaction / "rollback").mkdir(parents=True)
    (transaction / "stage").mkdir()
    files = []
    for name, new_content in restored.items():
        target = runtime / name
        old_content = original.get(name)
        if old_content is not None:
            target.write_text(old_content, encoding="utf-8")
            backup = transaction / "rollback" / name
            shutil.copy2(target, backup)
            old_hash = hashlib.sha256(old_content.encode()).hexdigest()
        else:
            old_hash = None
        target.write_text(new_content, encoding="utf-8")
        files.append({
            "path": name,
            "existed": old_content is not None,
            "original_sha256": old_hash,
            "restored_sha256": hashlib.sha256(new_content.encode()).hexdigest(),
            "state": "INSTALLED",
        })
    journal = {
        "format": "controlador-runtime-restore-journal",
        "version": 1,
        "transaction_id": transaction.name,
        "runtime_dir": str(runtime.resolve()),
        "state": "APPLYING",
        "files": files,
    }
    (transaction / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
    return runtime, transaction


def test_recovery_rolls_back_interrupted_restore_after_restart(tmp_path: Path):
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={"operation-memory.json": "old"},
        restored={"operation-memory.json": "new"},
    )

    result = recover_runtime_restore(runtime)

    assert result == [{"recovered": True, "action": "rolled-back"}]
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "old"
    assert not transaction.exists()


def test_recovery_removes_file_created_by_interrupted_restore(tmp_path: Path):
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={},
        restored={"operation-memory.json": "new"},
    )

    recover_runtime_restore(runtime)

    assert not (runtime / "operation-memory.json").exists()
    assert not transaction.exists()


def test_recovery_stops_on_external_modification_and_preserves_journal(tmp_path: Path):
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={"operation-memory.json": "old"},
        restored={"operation-memory.json": "new"},
    )
    (runtime / "operation-memory.json").write_text("external", encoding="utf-8")

    with pytest.raises(RuntimeError, match="changed externally"):
        recover_runtime_restore(runtime)

    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "external"
    assert (transaction / "journal.json").exists()
    assert (transaction / "rollback" / "operation-memory.json").read_text(encoding="utf-8") == "old"


def test_recovery_rejects_corrupted_journal_without_touching_target(tmp_path: Path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    target = runtime / "operation-memory.json"
    target.write_text("keep", encoding="utf-8")
    transaction = tmp_path / ".controlador-restore-corrupt"
    transaction.mkdir()
    (transaction / "journal.json").write_text("{broken", encoding="utf-8")

    with pytest.raises(RuntimeError, match="journal is unreadable"):
        recover_runtime_restore(runtime)

    assert target.read_text(encoding="utf-8") == "keep"
    assert transaction.exists()


def test_restore_recovers_previous_transaction_before_new_restore(tmp_path: Path):
    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={"operation-memory.json": "old"},
        restored={"operation-memory.json": "interrupted"},
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("new-backup", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    result = restore_backup(backup, runtime, replace=True)

    assert result["persistent_recovery_journal"] is True
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "new-backup"
    assert not transaction.exists()



def test_subprocess_crash_after_first_replace_recovers_on_next_process(tmp_path: Path):
    import subprocess
    import sys
    import textwrap

    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("new-memory", encoding="utf-8")
    (source / "operational-safety.json").write_text("new-safety", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text("old-memory", encoding="utf-8")

    crash_script = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path
        import core.runtime_portability as portability

        real_replace = portability.os.replace

        def crash_after_install(source, destination):
            if Path(source).parent.name == "stage":
                os._exit(73)
            return real_replace(source, destination)

        portability.os.replace = crash_after_install
        portability.restore_backup(sys.argv[1], sys.argv[2], replace=True)
        """
    )
    process = subprocess.run(
        [sys.executable, "-c", crash_script, str(backup), str(runtime)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert process.returncode == 73

    recovered = recover_runtime_restore(runtime)

    assert recovered == [{"recovered": True, "action": "rolled-back"}]
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "old-memory"
    assert not (runtime / "operational-safety.json").exists()
    assert not list(tmp_path.glob(".controlador-restore-*"))


def test_application_startup_recovers_before_runtime_construction():
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    recovery_call = app_source.index("RESTORE_RECOVERY = recover_runtime_restore(RUNTIME_DIR)")
    runtime_construction = app_source.index("OPERATIONAL_RUNTIME = build_operational_runtime(")
    assert recovery_call < runtime_construction



def test_wsgi_module_import_recovers_before_opening_runtime_services(tmp_path: Path):
    import os
    import subprocess
    import sys
    import textwrap

    runtime, transaction = _write_interrupted_restore(
        tmp_path,
        original={
            "operation-memory.json": '[{"timestamp":"2026-01-01T00:00:00+00:00","signal":"AGUARDAR","score":0.0,"decision":"AGUARDAR","reason":"pre-restore"}]'
        },
        restored={
            "operation-memory.json": '[{"timestamp":"2026-01-01T00:00:00+00:00","signal":"AGUARDAR","score":0.0,"decision":"AGUARDAR","reason":"interrupted"}]'
        },
    )
    script = textwrap.dedent(
        """
        import app
        from pathlib import Path
        runtime = Path(app.RUNTIME_DIR)
        assert app.RESTORE_RECOVERY == [{"recovered": True, "action": "rolled-back"}]
        import json
        restored_memory = json.loads((runtime / "operation-memory.json").read_text(encoding="utf-8"))
        assert restored_memory[0]["reason"] == "pre-restore"
        """
    )
    environment = os.environ.copy()
    environment["CONTROLADOR_RUNTIME_DIR"] = str(runtime)
    process = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert not transaction.exists()



def test_restore_refuses_to_run_while_live_runtime_process_holds_lock(tmp_path: Path):
    import subprocess
    import sys
    import textwrap

    from core.runtime_process_lock import RuntimeProcessLock

    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("restored", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text("live", encoding="utf-8")

    lock = RuntimeProcessLock(runtime / "controlador-runtime.lock")
    lock.acquire()
    try:
        script = textwrap.dedent(
            """
            import sys
            from core.runtime_portability import restore_backup
            try:
                restore_backup(sys.argv[1], sys.argv[2], replace=True)
            except RuntimeError as exc:
                if "já existe outra instância" in str(exc):
                    raise SystemExit(0)
                raise
            raise SystemExit(4)
            """
        )
        process = subprocess.run(
            [sys.executable, "-c", script, str(backup), str(runtime)],
            cwd=Path(__file__).resolve().parents[1],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert process.returncode == 0, process.stdout + process.stderr
        assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "live"
    finally:
        lock.release()


def test_backup_refuses_to_snapshot_a_live_runtime_process(tmp_path: Path):
    import subprocess
    import sys
    import textwrap

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text("live", encoding="utf-8")
    backup = tmp_path / "state.zip"
    script = textwrap.dedent(
        """
        import sys
        from core.runtime_process_lock import RuntimeProcessLock
        lock = RuntimeProcessLock(sys.argv[1])
        lock.acquire()
        print("LOCKED", flush=True)
        try:
            sys.stdin.readline()
        finally:
            lock.release()
        """
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(runtime / "controlador-runtime.lock")],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "LOCKED"
        with pytest.raises(RuntimeError, match="já existe outra instância"):
            create_backup(runtime, backup)
        assert not backup.exists()
    finally:
        if process.stdin is not None:
            process.stdin.write("\n")
            process.stdin.flush()
        process.wait(timeout=15)


def test_subprocess_crash_during_rollback_recovers_on_next_process(tmp_path: Path):
    import subprocess
    import sys
    import textwrap

    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("new-memory", encoding="utf-8")
    (source / "operational-safety.json").write_text("new-safety", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text("old-memory", encoding="utf-8")
    (runtime / "operational-safety.json").write_text("old-safety", encoding="utf-8")

    crash_script = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path
        import core.runtime_portability as portability

        real_replace = portability.os.replace

        def fail_install_then_crash_rollback(source, destination):
            source_path = Path(source)
            if source_path.parent.name == "stage" and source_path.name == "operational-safety.json":
                raise OSError("trigger rollback")
            if source_path.parent.name == "rollback":
                os._exit(74)
            return real_replace(source, destination)

        portability.os.replace = fail_install_then_crash_rollback
        portability.restore_backup(sys.argv[1], sys.argv[2], replace=True)
        """
    )
    process = subprocess.run(
        [sys.executable, "-c", crash_script, str(backup), str(runtime)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert process.returncode == 74

    recovered = recover_runtime_restore(runtime)

    assert recovered == [{"recovered": True, "action": "rolled-back"}]
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "old-memory"
    assert (runtime / "operational-safety.json").read_text(encoding="utf-8") == "old-safety"
    assert not list(tmp_path.glob(".controlador-restore-*"))


def test_subprocess_crash_after_commit_finishes_transaction_cleanup(tmp_path: Path):
    import subprocess
    import sys
    import textwrap

    source = tmp_path / "source"
    source.mkdir()
    (source / "operation-memory.json").write_text("committed-memory", encoding="utf-8")
    backup = tmp_path / "state.zip"
    create_backup(source, backup)

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    transaction_prefix = ".controlador-restore-"
    crash_script = textwrap.dedent(
        """
        import os
        import sys
        import shutil
        from pathlib import Path
        import core.runtime_portability as portability

        real_rmtree = portability.shutil.rmtree

        def crash_before_transaction_cleanup(path, *args, **kwargs):
            if Path(path).name.startswith(".controlador-restore-"):
                os._exit(75)
            return real_rmtree(path, *args, **kwargs)

        portability.shutil.rmtree = crash_before_transaction_cleanup
        portability.restore_backup(sys.argv[1], sys.argv[2], replace=True)
        """
    )
    process = subprocess.run(
        [sys.executable, "-c", crash_script, str(backup), str(runtime)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        timeout=30,
    )
    assert process.returncode == 75
    transactions = list(tmp_path.glob(f"{transaction_prefix}*"))
    assert len(transactions) == 1
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "committed-memory"

    recovered = recover_runtime_restore(runtime)

    assert recovered == [{"recovered": True, "action": "finalized-committed"}]
    assert not transactions[0].exists()
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "committed-memory"


def test_recovery_fails_closed_on_orphaned_transaction_directory(tmp_path: Path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    target = runtime / "operation-memory.json"
    target.write_text("keep", encoding="utf-8")
    orphan = tmp_path / ".controlador-restore-orphan"
    (orphan / "stage").mkdir(parents=True)
    (orphan / "rollback").mkdir()
    (orphan / "stage" / "operation-memory.json").write_text("staged", encoding="utf-8")

    with pytest.raises(RuntimeError, match="orphaned restore transaction"):
        recover_runtime_restore(runtime)

    assert target.read_text(encoding="utf-8") == "keep"
    assert orphan.exists()
    assert (orphan / "stage" / "operation-memory.json").read_text(encoding="utf-8") == "staged"


def test_restore_rejects_corrupt_backup_before_touching_runtime_state(tmp_path: Path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    target = runtime / "operation-memory.json"
    target.write_text("must-survive", encoding="utf-8")
    corrupt = tmp_path / "corrupt.zip"
    manifest = (
        '{"format":"controlador-runtime-portable","version":1,"files":['
        '{"path":"operation-memory.json","sha256":"' + "0" * 64 + '","size":7}]}'
    )
    with zipfile.ZipFile(corrupt, "w") as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("operation-memory.json", "tampered")

    with pytest.raises(ValueError, match="integrity failure"):
        restore_backup(corrupt, runtime, replace=True)

    assert target.read_text(encoding="utf-8") == "must-survive"
    assert not list(tmp_path.glob(".controlador-restore-*"))


def test_orphaned_scoped_transaction_in_sibling_runtime_does_not_block_recovery(
    tmp_path: Path,
):
    from core.runtime_portability import _runtime_restore_transaction_prefix

    runtime_a = tmp_path / "runtime-a"
    runtime_b = tmp_path / "runtime-b"
    runtime_a.mkdir()
    runtime_b.mkdir()

    sibling_orphan = tmp_path / (
        _runtime_restore_transaction_prefix(runtime_b) + "orphan"
    )
    (sibling_orphan / "stage").mkdir(parents=True)
    (sibling_orphan / "rollback").mkdir()

    assert recover_runtime_restore(runtime_a) == []
    assert sibling_orphan.exists()
    assert (sibling_orphan / "stage").is_dir()


def test_orphaned_scoped_transaction_for_own_runtime_fails_closed(tmp_path: Path):
    from core.runtime_portability import _runtime_restore_transaction_prefix

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    orphan = tmp_path / (
        _runtime_restore_transaction_prefix(runtime.resolve()) + "orphan"
    )
    (orphan / "stage").mkdir(parents=True)
    (orphan / "rollback").mkdir()

    with pytest.raises(RuntimeError, match="orphaned restore transaction"):
        recover_runtime_restore(runtime)

    assert orphan.exists()


def test_isolated_runtime_backup_validation_preserves_source_and_checks_sqlite(tmp_path: Path):
    from deployment.validate_runtime_backup import validate_runtime_backup

    runtime = tmp_path / "source-runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text('{"state":"preserve"}', encoding="utf-8")
    database = runtime / "decision-memory.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE decisions (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO decisions VALUES ('decision-1')")
    before = {
        name: __import__("hashlib").sha256((runtime / name).read_bytes()).hexdigest()
        for name in ("operation-memory.json", "decision-memory.sqlite")
    }

    report = validate_runtime_backup(runtime, tmp_path / "validation-output")

    after = {
        name: __import__("hashlib").sha256((runtime / name).read_bytes()).hexdigest()
        for name in ("operation-memory.json", "decision-memory.sqlite")
    }
    assert report["result"] == "PASS"
    assert report["manifest_verified"] is True
    assert report["source_unchanged"] is True
    assert report["isolated_restore_verified"] is True
    assert report["application_startup"] == "NOT_TESTED"
    assert before == after
    assert {item["path"] for item in report["restored_files"]} == set(before)
    assert next(
        item for item in report["restored_files"] if item["path"] == "decision-memory.sqlite"
    )["sqlite_integrity_check"] == "ok"


def test_isolated_runtime_backup_validation_rejects_nested_output_without_mutation(
    tmp_path: Path,
):
    from deployment.validate_runtime_backup import validate_runtime_backup

    runtime = tmp_path / "source-runtime"
    runtime.mkdir()
    (runtime / "operation-memory.json").write_text("preserve", encoding="utf-8")
    nested_output = runtime / "backup-output"

    with pytest.raises(ValueError, match="must be separate"):
        validate_runtime_backup(runtime, nested_output)

    assert not nested_output.exists()
    assert (runtime / "operation-memory.json").read_text(encoding="utf-8") == "preserve"
