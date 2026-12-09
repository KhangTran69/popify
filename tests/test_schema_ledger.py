from pathlib import Path

import pytest

from app import schema


class Ledger:
    def __init__(self, versions):
        self.versions = list(versions)

    def execute(self, statement):
        assert "order by version" in str(statement).lower()
        versions = self.versions

        class Result:
            def scalars(self):
                return iter(versions)

        return Result()


class MigrationDir:
    def __init__(self, paths):
        self.paths = list(paths)

    def glob(self, pattern):
        assert pattern == "*.sql"
        return iter(self.paths)


def test_migration_paths_are_sorted_and_fail_closed(tmp_path, monkeypatch):
    first = tmp_path / "001_first.sql"
    second = tmp_path / "002_second.sql"
    first.write_text("")
    second.write_text("")
    monkeypatch.setattr(schema, "MIGRATIONS", MigrationDir([second, first]))
    assert [path.name for path in schema.migration_paths()] == ["001_first.sql", "002_second.sql"]
    monkeypatch.setattr(schema, "MIGRATIONS", MigrationDir([]))
    with pytest.raises(RuntimeError, match="missing"):
        schema.migration_paths()


def test_pending_migrations_requires_a_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "MIGRATIONS", tmp_path)
    names = ["001_first.sql", "002_second.sql", "003_third.sql"]
    for name in names:
        (tmp_path / name).write_text("")
    assert [path.name for path in schema.pending_migrations(Ledger([]))] == names
    assert [path.name for path in schema.pending_migrations(Ledger(names[:2]))] == names[2:]
    assert schema.pending_migrations(Ledger(names)) == []
    with pytest.raises(RuntimeError, match="prefix"):
        schema.pending_migrations(Ledger(["002_second.sql"]))
    assert schema.ledger_is_current(Ledger(names))
    assert not schema.ledger_is_current(Ledger(names[:2]))
    assert not schema.ledger_is_current(Ledger([names[1], names[0], names[2]]))


def test_audit_append_only_migration_guards_all_mutation_paths():
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0011_audit_append_only.sql"
    )
    sql = migration.read_text(encoding="utf-8")
    assert "BEFORE UPDATE OR DELETE ON audit_events" in sql
    assert "BEFORE TRUNCATE ON audit_events" in sql
    assert "ENABLE ALWAYS TRIGGER audit_events_append_only" in sql
    assert "ENABLE ALWAYS TRIGGER audit_events_no_truncate" in sql
