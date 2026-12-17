import os
import sqlite3

import pytest

from finance.fiscal_schema import inspect_fiscal_database_readonly, migrate_fiscal_schema


def _legacy_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE fiscal_reserve_settings(category TEXT PRIMARY KEY, rate REAL NOT NULL);
        INSERT INTO fiscal_reserve_settings VALUES ('BR_DAY_TRADE', 20);
        CREATE TABLE fiscal_reserve_entries(
            entry_id TEXT PRIMARY KEY, category TEXT NOT NULL, entry_type TEXT NOT NULL,
            realized_result_brl REAL NOT NULL, reserve_rate REAL NOT NULL,
            reserve_amount_brl REAL NOT NULL, reference TEXT NOT NULL,
            occurred_on TEXT NOT NULL, created_at TEXT NOT NULL, notes TEXT NOT NULL
        );
        INSERT INTO fiscal_reserve_entries VALUES
        ('e1','BR_DAY_TRADE','REALIZED_RESULT',100,20,20,'ref1','2026-11-01','now','');
        CREATE UNIQUE INDEX ux_fiscal_reserve_category_reference
        ON fiscal_reserve_entries(category, reference);
        CREATE TABLE fiscal_reserve_pending_foreign(
            pending_id TEXT PRIMARY KEY, reference TEXT NOT NULL UNIQUE,
            original_amount REAL NOT NULL, original_currency TEXT NOT NULL,
            instrument TEXT NOT NULL, jurisdiction TEXT NOT NULL, occurred_on TEXT NOT NULL,
            fx_rate REAL, fx_date TEXT, fx_source TEXT, notes TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, created_at TEXT NOT NULL
        );
        INSERT INTO fiscal_reserve_pending_foreign VALUES
        ('p1','pending-ref',10,'USD','ETF','US','2026-11-01',NULL,NULL,NULL,'',
         'PENDING_CLASSIFICATION','now');
        CREATE TABLE fiscal_pending_reviews(
            review_id TEXT PRIMARY KEY, pending_id TEXT NOT NULL,
            candidate_classification TEXT NOT NULL, confirmed_jurisdiction TEXT NOT NULL,
            reviewer_name TEXT NOT NULL, reviewer_role TEXT NOT NULL,
            professional_registration TEXT NOT NULL, evidence_reference TEXT NOT NULL,
            reviewed_on TEXT NOT NULL, review_notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(pending_id) REFERENCES fiscal_reserve_pending_foreign(pending_id)
        );
        INSERT INTO fiscal_pending_reviews VALUES
        ('r1','p1','ETF','US','Reviewer','contador','CRC-X','DOC-X','2026-11-02','','now');
    """)
    db.commit()
    db.close()



def test_migration_blocks_ownerless_legacy_rows_without_mutating_them(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.sqlite3")
    _legacy_db(path)
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    before = sqlite3.connect(path).execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    with pytest.raises(RuntimeError, match="sem coluna owner_id"):
        migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        after = db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        assert before == after
        assert db.execute("SELECT COUNT(*) FROM fiscal_reserve_entries").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM fiscal_reserve_pending_foreign").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM fiscal_pending_reviews").fetchone()[0] == 1


def test_clean_install_migration_is_idempotent(tmp_path, monkeypatch):
    path = str(tmp_path / "clean.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    first = migrate_fiscal_schema(path)
    second = migrate_fiscal_schema(path)
    assert first == second
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM fiscal_reserve_entries").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM fiscal_pending_reviews").fetchone()[0] == 0
        assert db.execute(
            "SELECT rate FROM fiscal_reserve_settings WHERE owner_id=? AND category='BR_DAY_TRADE'",
            (first,),
        ).fetchone()[0] == 20.0


def test_clean_install_installs_append_only_review_triggers(tmp_path, monkeypatch):
    path = str(tmp_path / "clean-review-history.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        trigger_names = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert {
            "fiscal_pending_reviews_no_update",
            "fiscal_pending_reviews_no_delete",
        } <= trigger_names

def test_owner_scoped_fast_path_keeps_foreign_review_history_append_only(tmp_path, monkeypatch):
    path = str(tmp_path / "owner-review-history.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO fiscal_reserve_pending_foreign "
            "(pending_id,owner_id,reference,original_amount,original_currency,instrument,"
            "jurisdiction,occurred_on,notes,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("p1", owner, "review-target", 10, "USD", "ETF", "US",
             "2026-11-03", "", "PENDING_CLASSIFICATION", "now"),
        )
        db.execute(
            "INSERT INTO fiscal_pending_reviews "
            "(review_id,owner_id,pending_id,candidate_classification,confirmed_jurisdiction,"
            "reviewer_name,reviewer_role,professional_registration,evidence_reference,"
            "reviewed_on,review_notes,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("r1", owner, "p1", "ETF", "US", "Reviewer", "contador",
             "CRC-X", "DOC-X", "2026-11-03", "", "now"),
        )

    # The fast path must preserve/reinstall the guards on every migration.
    migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "UPDATE fiscal_pending_reviews SET review_notes='tampered' WHERE review_id='r1'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM fiscal_pending_reviews WHERE review_id='r1'")


def test_migration_reinstalls_domestic_review_guards_if_missing(tmp_path, monkeypatch):
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
    from finance.fiscal_identity import configured_fiscal_owner_id

    path = str(tmp_path / "domestic-review-history.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = configured_fiscal_owner_id()
    queue = FiscalDomesticPendingQueue(path)
    queue.add(owner, {
        "reference": "BR-REVIEW-1",
        "instrument": "ETF",
        "occurred_on": "2026-11-03",
    })

    # Simulate a legacy/external writer dropping the guards before startup migration.
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER fiscal_domestic_pending_reviews_no_update")
        db.execute("DROP TRIGGER fiscal_domestic_pending_reviews_no_delete")

    migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        trigger_names = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert {
            "fiscal_domestic_pending_reviews_no_update",
            "fiscal_domestic_pending_reviews_no_delete",
        } <= trigger_names


def test_rebuild_path_reinstalls_domestic_review_guards_if_missing(tmp_path, monkeypatch):
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
    from finance.fiscal_identity import configured_fiscal_owner_id

    path = str(tmp_path / "domestic-review-rebuild.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = configured_fiscal_owner_id()
    migrate_fiscal_schema(path)
    queue = FiscalDomesticPendingQueue(path)
    item = queue.add(owner, {
        "reference": "BR-REVIEW-REBUILD-1",
        "instrument": "ETF",
        "occurred_on": "2026-11-03",
    })
    queue.record_review(owner, item["pending_id"], {
        "candidate_classification": "BR_DAY_TRADE",
        "confirmed_jurisdiction": "BR",
        "reviewer_name": "Reviewer",
        "reviewer_role": "contador",
        "professional_registration": "CRC-X",
        "evidence_reference": "DOC-X",
        "reviewed_on": "2026-11-03",
    })

    # Force the legacy/rebuild path while preserving the domestic review tables.
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER fiscal_domestic_pending_reviews_no_update")
        db.execute("DROP TRIGGER fiscal_domestic_pending_reviews_no_delete")
        db.execute("DROP TABLE fiscal_reserve_settings")
        db.execute(
            "CREATE TABLE fiscal_reserve_settings("
            "owner_id TEXT NOT NULL, category TEXT NOT NULL, rate REAL NOT NULL, "
            "PRIMARY KEY(owner_id, category))"
        )
        db.execute(
            "INSERT INTO fiscal_reserve_settings VALUES(?, 'BR_DAY_TRADE', 20)",
            (owner,),
        )

    assert migrate_fiscal_schema(path) == owner

    with sqlite3.connect(path) as db:
        trigger_names = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert {
            "fiscal_domestic_pending_reviews_no_update",
            "fiscal_domestic_pending_reviews_no_delete",
        } <= trigger_names
        review = db.execute(
            "SELECT review_id FROM fiscal_domestic_pending_reviews LIMIT 1"
        ).fetchone()
        assert review is not None
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "UPDATE fiscal_domestic_pending_reviews SET review_notes='tampered' WHERE review_id=?",
                (review[0],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "DELETE FROM fiscal_domestic_pending_reviews WHERE review_id=?",
                (review[0],),
            )


def test_migration_without_configured_identity_changes_nothing(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy.sqlite3")
    _legacy_db(path)
    monkeypatch.delenv("CONTROLADOR_SINGLE_USER_IDENTITY", raising=False)
    before = sqlite3.connect(path).execute(
        "SELECT sql FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    with pytest.raises(RuntimeError):
        migrate_fiscal_schema(path)
    after = sqlite3.connect(path).execute(
        "SELECT sql FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    assert before == after



def test_migration_refuses_to_reassign_an_existing_owner(tmp_path, monkeypatch):
    path = str(tmp_path / "owned.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "first-owner")
    first_owner = migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO fiscal_reserve_entries "
            "(entry_id,owner_id,category,entry_type,realized_result_brl,reserve_rate,"
            "reserve_amount_brl,reference,occurred_on,created_at,notes) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("e1", first_owner, "BR_DAY_TRADE", "REALIZED_RESULT", 100, 20, 20,
             "ref1", "2026-11-01", "now", ""),
        )
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "different-owner")
    with pytest.raises(RuntimeError, match="não corresponde ao proprietário"):
        migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT DISTINCT owner_id FROM fiscal_reserve_entries").fetchall() == [(first_owner,)]

def test_migration_adds_signed_result_fields_to_existing_owner_schema(tmp_path, monkeypatch):
    path = str(tmp_path / "owned.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = migrate_fiscal_schema(path)
    db = sqlite3.connect(path)
    db.execute(
        "INSERT INTO fiscal_reserve_pending_foreign "
        "(pending_id,owner_id,reference,original_amount,original_currency,instrument,jurisdiction,"
        "occurred_on,notes,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("p1", owner, "legacy", 10, "USD", "ETF", "US",
         "2026-11-03", "", "PENDING_CLASSIFICATION", "now"),
    )
    db.commit()
    db.execute("ALTER TABLE fiscal_reserve_pending_foreign DROP COLUMN record_kind")
    db.execute("ALTER TABLE fiscal_reserve_pending_foreign DROP COLUMN original_result")
    for column in ("tax_residency_at_event", "income_nature", "event_type", "fx_conversion_method"):
        db.execute(f"ALTER TABLE fiscal_reserve_pending_foreign DROP COLUMN {column}")
    db.commit()
    db.close()

    migrate_fiscal_schema(path)
    db = sqlite3.connect(path)
    columns = {row[1] for row in db.execute("PRAGMA table_info(fiscal_reserve_pending_foreign)")}
    assert {"original_result", "record_kind", "tax_residency_at_event", "income_nature", "event_type", "fx_conversion_method"} <= columns
    assert db.execute(
        "SELECT original_result,record_kind,tax_residency_at_event,income_nature,event_type,fx_conversion_method "
        "FROM fiscal_reserve_pending_foreign WHERE pending_id='p1'"
    ).fetchone() == (None, "ASSET_AMOUNT", "NOT_INFORMED", "NOT_INFORMED", "NOT_INFORMED", "NOT_INFORMED")
    db.close()

def test_rebuild_preserves_signed_results_in_partially_migrated_owner_schema(tmp_path, monkeypatch):
    path = str(tmp_path / "partially-owned.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = migrate_fiscal_schema(path)
    db = sqlite3.connect(path)
    db.execute(
        "INSERT INTO fiscal_reserve_pending_foreign "
        "(pending_id,owner_id,reference,original_amount,original_result,record_kind,"
        "original_currency,instrument,jurisdiction,occurred_on,tax_residency_at_event,"
        "income_nature,event_type,fx_conversion_method,notes,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("p1", owner, "signed-result", 12.5, -12.5, "REALIZED_RESULT",
         "EUR", "FUTURES", "PENDING_REVIEW", "2026-11-03", "BRAZIL",
         "CAPITAL_GAIN", "DISPOSAL", "PTAX_SELL", "",
         "PENDING_CLASSIFICATION", "now"),
    )
    # Simulate a partially migrated database: one fiscal table still has its
    # legacy shape, forcing the atomic rebuild path for all four tables.
    db.execute("DROP TABLE fiscal_reserve_settings")
    db.execute(
        "CREATE TABLE fiscal_reserve_settings(owner_id TEXT NOT NULL, category TEXT NOT NULL, rate REAL NOT NULL, rate_source TEXT NOT NULL DEFAULT 'LEGACY_UNKNOWN', PRIMARY KEY(owner_id, category))"
    )
    db.execute("INSERT INTO fiscal_reserve_settings(owner_id,category,rate) VALUES(?, 'BR_DAY_TRADE',20)", (owner,))
    db.commit()
    db.close()

    assert migrate_fiscal_schema(path) == owner
    db = sqlite3.connect(path)
    assert db.execute(
        "SELECT original_amount,original_result,record_kind,tax_residency_at_event,income_nature,event_type,fx_conversion_method FROM "
        "fiscal_reserve_pending_foreign WHERE pending_id='p1'"
    ).fetchone() == (12.5, -12.5, "REALIZED_RESULT", "BRAZIL", "CAPITAL_GAIN", "DISPOSAL", "PTAX_SELL")
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()


def test_existing_owner_schema_repairs_missing_default_rate_without_overwriting_custom_rate(tmp_path, monkeypatch):
    path = str(tmp_path / "owned-missing-rate.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner@example.com")
    owner = migrate_fiscal_schema(path)
    db = sqlite3.connect(path)
    db.execute(
        "DELETE FROM fiscal_reserve_settings WHERE owner_id=? AND category='BR_DAY_TRADE'",
        (owner,),
    )
    db.commit()
    db.close()

    assert migrate_fiscal_schema(path) == owner
    db = sqlite3.connect(path)
    assert db.execute(
        "SELECT rate FROM fiscal_reserve_settings WHERE owner_id=? AND category='BR_DAY_TRADE'",
        (owner,),
    ).fetchone() == (20.0,)
    db.execute(
        "UPDATE fiscal_reserve_settings SET rate=17.5 WHERE owner_id=? AND category='BR_DAY_TRADE'",
        (owner,),
    )
    db.commit()
    db.close()

    migrate_fiscal_schema(path)
    db = sqlite3.connect(path)
    assert db.execute(
        "SELECT rate FROM fiscal_reserve_settings WHERE owner_id=? AND category='BR_DAY_TRADE'",
        (owner,),
    ).fetchone() == (17.5,)
    db.close()

def test_migration_refuses_a_different_owner_for_domestic_pending_queue(tmp_path, monkeypatch):
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
    from finance.fiscal_identity import configured_fiscal_owner_id

    path = str(tmp_path / "domestic-owned.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    owner = configured_fiscal_owner_id()
    queue = FiscalDomesticPendingQueue(path)
    queue.add(owner, {
        "reference": "BR-OWNER-A",
        "instrument": "ETF",
        "occurred_on": "2026-11-03",
    })
    migrate_fiscal_schema(path)

    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-b")
    with pytest.raises(RuntimeError, match="não corresponde ao proprietário"):
        migrate_fiscal_schema(path)
    assert queue.list_pending(owner)["total"] == 1



def test_partial_rebuild_refuses_ownerless_legacy_settings_with_existing_owner_data(tmp_path, monkeypatch):
    path = str(tmp_path / "partial-owner-mismatch.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    owner_a = migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO fiscal_reserve_entries "
            "(entry_id,owner_id,category,entry_type,realized_result_brl,reserve_rate,"
            "reserve_amount_brl,reference,occurred_on,created_at,notes) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("e1", owner_a, "BR_DAY_TRADE", "REALIZED_RESULT", 100, 20, 20,
             "ref1", "2026-11-01", "now", ""),
        )
        db.execute("DROP TABLE fiscal_reserve_settings")
        db.execute(
            "CREATE TABLE fiscal_reserve_settings(category TEXT PRIMARY KEY, rate REAL NOT NULL)"
        )
        db.execute("INSERT INTO fiscal_reserve_settings VALUES('BR_DAY_TRADE', 20)")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-b")
    with pytest.raises(RuntimeError, match="sem coluna owner_id"):
        migrate_fiscal_schema(path)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT DISTINCT owner_id FROM fiscal_reserve_entries"
        ).fetchall() == [(owner_a,)]
        assert db.execute(
            "SELECT COUNT(*) FROM fiscal_reserve_entries"
        ).fetchone()[0] == 1
        settings_columns = {
            row[1] for row in db.execute("PRAGMA table_info(fiscal_reserve_settings)")
        }
        assert "owner_id" not in settings_columns
        assert db.execute(
            "SELECT rate FROM fiscal_reserve_settings WHERE category='BR_DAY_TRADE'"
        ).fetchone() == (20.0,)

def test_owner_scoped_fast_path_rejects_orphaned_foreign_reviews(tmp_path, monkeypatch):
    path = str(tmp_path / "owner-scoped-orphan.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    owner = migrate_fiscal_schema(path)

    # Simulate corruption introduced by an external writer that did not enable
    # SQLite foreign-key enforcement on its connection.
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO fiscal_pending_reviews "
            "(review_id,owner_id,pending_id,candidate_classification,confirmed_jurisdiction,"
            "reviewer_name,reviewer_role,professional_registration,evidence_reference,"
            "reviewed_on,review_notes,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("orphan-review", owner, "missing-pending", "ETF", "US", "Reviewer",
             "contador", "CRC-X", "DOC-X", "2026-11-04", "", "now"),
        )

    with pytest.raises(RuntimeError, match="integridade referencial inválida"):
        migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM fiscal_pending_reviews WHERE review_id='orphan-review'"
        ).fetchone()[0] == 1

def test_standalone_application_migrates_owner_schema_after_lock_and_before_repositories():
    import ast
    from pathlib import Path

    runtime_path = Path(__file__).resolve().parents[1] / "integration" / "standalone_runtime.py"
    tree = ast.parse(runtime_path.read_text(encoding="utf-8"))
    fiscal_selector = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_select_local_fiscal_repositories"
    )
    migration_lines = [
        node.lineno for node in ast.walk(fiscal_selector)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "migrate_fiscal_schema"
    ]
    repository_lines = [
        node.lineno for node in ast.walk(fiscal_selector)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"FiscalReserve", "FiscalPendingQueue", "FiscalDomesticPendingQueue"}
    ]

    runtime_class = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "StandaloneRuntime"
    )
    initializer = next(
        node for node in runtime_class.body
        if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    )
    process_lock_acquire_lines = [
        node.lineno for node in ast.walk(initializer)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "acquire"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "process_lock"
    ]
    fiscal_selector_call_lines = [
        node.lineno for node in ast.walk(initializer)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_select_local_fiscal_repositories"
    ]

    assert process_lock_acquire_lines, "standalone runtime must acquire its process lock"
    assert fiscal_selector_call_lines, "standalone runtime must select fiscal repositories"
    assert migration_lines, "local fiscal selector must apply the owner-scoped migration"
    assert repository_lines, "local fiscal selector must initialize fiscal repositories"
    assert min(process_lock_acquire_lines) < min(fiscal_selector_call_lines), (
        "process exclusivity must be acquired before fiscal repository selection"
    )
    assert min(migration_lines) < min(repository_lines), (
        "owner-scoped migration must run before fiscal repository initialization"
    )
    source = runtime_path.read_text(encoding="utf-8")
    assert "build_demo_execution_port" not in source
    assert "OperationalRuntime" not in source

def test_schema_validator_rejects_partial_unique_index_as_full_owner_constraint():
    from finance.fiscal_schema import _has_unique_index

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.execute(
            "CREATE TABLE fiscal_reserve_pending_foreign "
            "(owner_id TEXT NOT NULL, reference TEXT, status TEXT NOT NULL)"
        )
        db.execute(
            "CREATE UNIQUE INDEX ux_partial_owner_reference "
            "ON fiscal_reserve_pending_foreign(owner_id, reference) "
            "WHERE status = 'PENDING_CLASSIFICATION'"
        )

        assert _has_unique_index(
            db, "fiscal_reserve_pending_foreign", ("owner_id", "reference")
        ) is False
    finally:
        db.close()

def test_owner_fast_path_rebuilds_global_reference_uniqueness(tmp_path, monkeypatch):
    path = str(tmp_path / "wrong-owner-constraints.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    owner = migrate_fiscal_schema(path)

    # Simulate owner-tagged tables with global uniqueness and an incomplete FK.
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DROP TABLE fiscal_pending_reviews")
        db.execute("DROP TABLE fiscal_reserve_pending_foreign")
        db.execute("""CREATE TABLE fiscal_reserve_pending_foreign (
            pending_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, reference TEXT NOT NULL UNIQUE,
            original_amount REAL NOT NULL, original_currency TEXT NOT NULL, instrument TEXT NOT NULL,
            jurisdiction TEXT NOT NULL, occurred_on TEXT NOT NULL, fx_rate REAL, fx_date TEXT,
            fx_source TEXT, notes TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
            original_result REAL, record_kind TEXT NOT NULL DEFAULT 'ASSET_AMOUNT',
            tax_residency_at_event TEXT NOT NULL DEFAULT 'NOT_INFORMED',
            income_nature TEXT NOT NULL DEFAULT 'NOT_INFORMED', event_type TEXT NOT NULL DEFAULT 'NOT_INFORMED',
            fx_conversion_method TEXT NOT NULL DEFAULT 'NOT_INFORMED', created_at TEXT NOT NULL
        )""")
        db.execute("""INSERT INTO fiscal_reserve_pending_foreign
            (pending_id,owner_id,reference,original_amount,original_currency,instrument,jurisdiction,occurred_on,notes,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("p1", owner, "kept-ref", 25, "USD", "ETF", "US", "2026-11-05", "", "PENDING_CLASSIFICATION", "now"))
        db.execute("""CREATE TABLE fiscal_pending_reviews (
            review_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, pending_id TEXT NOT NULL,
            candidate_classification TEXT NOT NULL, confirmed_jurisdiction TEXT NOT NULL,
            reviewer_name TEXT NOT NULL, reviewer_role TEXT NOT NULL, professional_registration TEXT NOT NULL,
            evidence_reference TEXT NOT NULL, reviewed_on TEXT NOT NULL, review_notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, FOREIGN KEY(pending_id) REFERENCES fiscal_reserve_pending_foreign(pending_id)
        )""")

    assert migrate_fiscal_schema(path) == owner
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id,reference FROM fiscal_reserve_pending_foreign WHERE pending_id='p1'"
        ).fetchone() == (owner, "kept-ref")
        unique_indexes = [
            row[1] for row in db.execute("PRAGMA index_list(fiscal_reserve_pending_foreign)") if row[2]
        ]
        indexed_columns = [
            tuple(row[2] for row in db.execute(f"PRAGMA index_info('{name}')"))
            for name in unique_indexes
        ]
        assert ("owner_id", "reference") in indexed_columns
        assert ("owner_id", "pending_id") in indexed_columns
        foreign_keys = list(db.execute("PRAGMA foreign_key_list(fiscal_pending_reviews)"))
        assert {(row[3], row[4]) for row in foreign_keys} == {
            ("owner_id", "owner_id"), ("pending_id", "pending_id")
        }
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("""INSERT INTO fiscal_reserve_pending_foreign
                (pending_id,owner_id,reference,original_amount,original_currency,instrument,jurisdiction,occurred_on,notes,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("p2", owner, "kept-ref", 10, "USD", "ETF", "US", "2026-11-05", "", "PENDING_CLASSIFICATION", "now"))


def test_migration_fails_closed_on_malformed_domestic_queue_constraints(tmp_path, monkeypatch):
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue

    path = str(tmp_path / "malformed-domestic.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    queue = FiscalDomesticPendingQueue(path)
    from finance.fiscal_identity import configured_fiscal_owner_id
    owner = configured_fiscal_owner_id()
    queue.add(owner, {
        "reference": "BR-KEEP-001",
        "instrument": "ETF",
        "occurred_on": "2026-11-05",
    })
    migrate_fiscal_schema(path)

    # Simulate a historical schema with globally unique references and a
    # review FK that checks pending_id but does not bind owner_id.
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DROP TABLE fiscal_domestic_pending_reviews")
        db.execute("DROP TABLE fiscal_reserve_pending_domestic")
        db.execute("""CREATE TABLE fiscal_reserve_pending_domestic (
            pending_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, reference TEXT NOT NULL UNIQUE,
            category_candidate TEXT NOT NULL DEFAULT '', instrument TEXT NOT NULL,
            market_scope TEXT NOT NULL DEFAULT '', occurred_on TEXT NOT NULL,
            realized_result_brl REAL, notes TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        db.execute("""INSERT INTO fiscal_reserve_pending_domestic
            (pending_id,owner_id,reference,instrument,occurred_on,status,created_at)
            VALUES('br-p1',?,'BR-KEEP-001','ETF','2026-11-05','PENDING_CLASSIFICATION','now')""",
            (owner,))
        db.execute("""CREATE TABLE fiscal_domestic_pending_reviews (
            review_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, pending_id TEXT NOT NULL,
            candidate_classification TEXT NOT NULL, confirmed_jurisdiction TEXT NOT NULL,
            reviewer_name TEXT NOT NULL, reviewer_role TEXT NOT NULL, professional_registration TEXT NOT NULL,
            evidence_reference TEXT NOT NULL, reviewed_on TEXT NOT NULL, review_notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(pending_id) REFERENCES fiscal_reserve_pending_domestic(pending_id)
        )""")

    with pytest.raises(RuntimeError, match="Esquema da fila brasileira pendente inválido"):
        migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        row = db.execute(
            "SELECT owner_id,reference FROM fiscal_reserve_pending_domestic WHERE pending_id='br-p1'"
        ).fetchone()
        assert row == (owner, "BR-KEEP-001")


def test_migration_fails_closed_when_only_one_domestic_queue_table_exists(tmp_path, monkeypatch):
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue

    path = str(tmp_path / "partial-domestic.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "partial-domestic-owner")
    queue = FiscalDomesticPendingQueue(path)
    owner = migrate_fiscal_schema(path)
    queue.add(owner, {
        "reference": "BR-PARTIAL-KEEP",
        "instrument": "ETF",
        "occurred_on": "2026-11-05",
    })

    # Simulate an interrupted/manual schema change that removed only the
    # review table while leaving the owner-scoped pending records in place.
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE fiscal_domestic_pending_reviews")

    with pytest.raises(RuntimeError, match="Esquema da fila brasileira pendente incompleto"):
        migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        row = db.execute(
            "SELECT owner_id,reference FROM fiscal_reserve_pending_domestic "
            "WHERE reference='BR-PARTIAL-KEEP'"
        ).fetchone()
        assert row == (owner, "BR-PARTIAL-KEEP")



def test_owner_fast_path_rebuilds_cascading_review_fk_as_restrict(tmp_path, monkeypatch):
    path = str(tmp_path / "cascading-review-fk.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "owner-a")
    owner = migrate_fiscal_schema(path)

    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO fiscal_reserve_pending_foreign "
            "(pending_id,owner_id,reference,original_amount,original_currency,instrument,"
            "jurisdiction,occurred_on,notes,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("p1", owner, "ref-1", 10, "USD", "ETF", "PENDING_REVIEW",
             "2026-11-05", "", "PENDING_CLASSIFICATION", "now"),
        )
        db.execute("DROP TABLE fiscal_pending_reviews")
        db.execute("""CREATE TABLE fiscal_pending_reviews (
            review_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, pending_id TEXT NOT NULL,
            candidate_classification TEXT NOT NULL, confirmed_jurisdiction TEXT NOT NULL,
            reviewer_name TEXT NOT NULL, reviewer_role TEXT NOT NULL,
            professional_registration TEXT NOT NULL, evidence_reference TEXT NOT NULL,
            reviewed_on TEXT NOT NULL, review_notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(owner_id,pending_id)
                REFERENCES fiscal_reserve_pending_foreign(owner_id,pending_id)
                ON DELETE CASCADE
        )""")
        db.execute(
            "INSERT INTO fiscal_pending_reviews VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("r1", owner, "p1", "ETF", "PENDING_REVIEW", "Reviewer", "contador",
             "CRC-X", "DOC-X", "2026-11-05", "", "now"),
        )

    assert migrate_fiscal_schema(path) == owner
    with sqlite3.connect(path) as db:
        foreign_keys = list(db.execute("PRAGMA foreign_key_list(fiscal_pending_reviews)"))
        assert foreign_keys
        assert {row[6] for row in foreign_keys} == {"RESTRICT"}
        assert db.execute(
            "SELECT COUNT(*) FROM fiscal_pending_reviews WHERE review_id='r1'"
        ).fetchone()[0] == 1
        db.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "DELETE FROM fiscal_reserve_pending_foreign WHERE pending_id='p1'"
            )



def test_migration_adds_and_preserves_structured_foreign_evidence_fields(tmp_path, monkeypatch):
    from finance.fiscal_pending_queue import FiscalPendingQueue

    path = str(tmp_path / "structured-evidence-migration.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "structured-owner")
    owner = migrate_fiscal_schema(path)
    queue = FiscalPendingQueue(path)
    pending = queue.add(owner, {
        "reference": "STRUCTURED-KEEP",
        "original_amount": 500,
        "original_currency": "USD",
        "instrument": "ETF",
        "jurisdiction": "US",
        "occurred_on": "2026-11-05",
        "institution": "Broker US",
        "custody_location": "Foreign custodian",
        "contract_type": "ETF spot",
        "acquisition_cost": 450,
        "transaction_fees": 3.25,
        "foreign_tax_paid": 8,
    })

    # Force the atomic rebuild path; the pending table must retain all evidence.
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE fiscal_reserve_settings")
        db.execute(
            "CREATE TABLE fiscal_reserve_settings("
            "owner_id TEXT NOT NULL, category TEXT NOT NULL, rate REAL NOT NULL, "
            "PRIMARY KEY(owner_id, category))"
        )
        db.execute(
            "INSERT INTO fiscal_reserve_settings VALUES(?, 'BR_DAY_TRADE', 20)",
            (owner,),
        )
    assert migrate_fiscal_schema(path) == owner

    stored = queue.list_pending(owner)["items"][0]
    assert stored["pending_id"] == pending["pending_id"]
    assert stored["institution"] == "Broker US"
    assert stored["custody_location"] == "Foreign custodian"
    assert stored["contract_type"] == "ETF spot"
    assert stored["acquisition_cost"] == 450
    assert stored["transaction_fees"] == 3.25
    assert stored["foreign_tax_paid"] == 8
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []



def test_database_rejects_negative_or_out_of_range_foreign_cost_evidence(tmp_path, monkeypatch):
    from finance.fiscal_pending_queue import FiscalPendingQueue

    path = str(tmp_path / "cost-checks.sqlite3")
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "cost-check-owner")
    owner = migrate_fiscal_schema(path)
    queue = FiscalPendingQueue(path)
    pending = queue.add(owner, {
        "reference": "COST-CHECK-RECORD",
        "original_amount": 100,
        "original_currency": "USD",
        "instrument": "ETF",
        "jurisdiction": "US",
        "occurred_on": "2026-11-06",
    })

    with sqlite3.connect(path) as db:
        for field in ("acquisition_cost", "transaction_fees", "foreign_tax_paid"):
            try:
                db.execute(
                    f"UPDATE fiscal_reserve_pending_foreign SET {field}=-1 WHERE pending_id=?",
                    (pending["pending_id"],),
                )
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"database must reject negative {field}")
            try:
                db.execute(
                    f"UPDATE fiscal_reserve_pending_foreign SET {field}=1000000000001 WHERE pending_id=?",
                    (pending["pending_id"],),
                )
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError(f"database must reject out-of-range {field}")



def test_readonly_fiscal_inventory_reports_ownership_shape_without_mutating(tmp_path):
    path = tmp_path / "legacy-fiscal.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE fiscal_reserve_entries (
                entry_id TEXT PRIMARY KEY,
                owner_id TEXT,
                realized_result_brl REAL NOT NULL
            );
            INSERT INTO fiscal_reserve_entries VALUES
                ('entry-a', 'legacy-owner-secret-a', 100.0),
                ('entry-b', 'legacy-owner-secret-b', 50.0);
            CREATE TABLE fiscal_legacy_custom (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            INSERT INTO fiscal_legacy_custom VALUES ('x', 'do-not-expose');
        """)
        schema_before = db.execute("PRAGMA schema_version").fetchone()[0]

    inventory = inspect_fiscal_database_readonly(str(path))

    assert inventory["status"] == "READ_ONLY_FISCAL_INVENTORY"
    assert inventory["migration_performed"] is False
    assert inventory["writes_performed"] is False
    assert inventory["tenant_assignments_inferred"] is False
    assert inventory["owner_identifiers_exposed"] is False
    assert inventory["tables"]["fiscal_reserve_entries"]["row_count"] == 2
    assert inventory["tables"]["fiscal_reserve_entries"]["owner_id_distinct_count"] == 2
    assert inventory["tables"]["fiscal_reserve_entries"]["owner_id_null_count"] == 0
    assert inventory["unclassified_tables"] == ["fiscal_legacy_custom"]
    assert any(
        item["code"] == "MULTIPLE_OWNERS"
        and item["table"] == "fiscal_reserve_entries"
        for item in inventory["findings"]
    )
    assert inventory["requires_manual_reconciliation"] is True
    assert "legacy-owner-secret-a" not in repr(inventory)
    assert "do-not-expose" not in repr(inventory)

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA schema_version").fetchone()[0] == schema_before
        assert db.execute("SELECT COUNT(*) FROM fiscal_reserve_entries").fetchone()[0] == 2


def test_readonly_fiscal_inventory_refuses_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        inspect_fiscal_database_readonly(str(tmp_path / "does-not-exist.sqlite3"))



def test_readonly_inventory_reports_ownerless_rows_and_orphan_reviews_without_values(tmp_path):
    path = tmp_path / "fiscal-findings.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE fiscal_reserve_entries (
                entry_id TEXT PRIMARY KEY,
                realized_result_brl REAL NOT NULL
            );
            INSERT INTO fiscal_reserve_entries VALUES ('private-entry-id', 1234.56);
            CREATE TABLE fiscal_reserve_pending_foreign (
                owner_id TEXT NOT NULL,
                pending_id TEXT NOT NULL,
                PRIMARY KEY(owner_id, pending_id)
            );
            INSERT INTO fiscal_reserve_pending_foreign VALUES ('private-owner-id', 'pending-1');
            CREATE TABLE fiscal_pending_reviews (
                review_id TEXT PRIMARY KEY,
                owner_id TEXT,
                pending_id TEXT
            );
            INSERT INTO fiscal_pending_reviews VALUES ('private-review-id', 'private-owner-id', 'missing-pending');
        """)

    inventory = inspect_fiscal_database_readonly(str(path))
    codes = {item["code"] for item in inventory["findings"]}

    assert "OWNER_COLUMN_MISSING" in codes
    assert "ORPHAN_REVIEW_RECORDS" in codes
    assert "COMPOSITE_OWNER_FOREIGN_KEY_MISSING" in codes
    assert inventory["requires_manual_reconciliation"] is True
    rendered = repr(inventory)
    assert "private-owner-id" not in rendered
    assert "private-entry-id" not in rendered
    assert "private-review-id" not in rendered
    assert "1234.56" not in rendered
