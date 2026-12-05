import pytest

from app import schema


class Ledger:
    def __init__(self, versions):
        self.versions = list(versions)

    def execute(self, _statement):
        versions = self.versions

        class Result:
            def scalars(self):
                return iter(versions)

        return Result()


def test_migration_paths_are_sorted_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "MIGRATIONS", tmp_path)
    (tmp_path / "002_second.sql").write_text("")
    (tmp_path / "001_first.sql").write_text("")
    assert [path.name for path in schema.migration_paths()] == ["001_first.sql", "002_second.sql"]
    (tmp_path / "001_first.sql").unlink()
    (tmp_path / "002_second.sql").unlink()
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
