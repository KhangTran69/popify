import json

import pytest

from scripts.audit_checkpoint import compare, make_checkpoint, publish, read_checkpoint

KEY = b"a" * 32


def test_late_lower_sequence_commit_and_new_rows_are_not_false_tampering():
    before = make_checkpoint(KEY, [(2, '{"actor":"synthetic-secret"}')])
    after = make_checkpoint(KEY, [(1, "{}"), (2, '{"actor":"synthetic-secret"}'), (3, "{}")])
    assert compare(KEY, before, after) == {
        "status": "verified",
        "previous_rows": 1,
        "current_rows": 3,
        "missing_rows": 0,
        "changed_rows": 0,
        "additional_rows": 2,
    }
    assert "synthetic-secret" not in json.dumps(after)


def test_missing_changed_and_wrong_key_fail_closed():
    before = make_checkpoint(KEY, [(1, "a"), (2, "b"), (3, "c")])
    after = make_checkpoint(KEY, [(2, "changed"), (3, "c"), (4, "d")])
    result = compare(KEY, before, after)
    assert result["status"] == "inconsistent"
    assert result["missing_rows"] == result["changed_rows"] == 1
    with pytest.raises(ValueError, match="authentication"):
        compare(b"b" * 32, before, after)
    before["entries"].clear()
    with pytest.raises(ValueError, match="authentication"):
        compare(KEY, before, after)


def test_checkpoint_publication_is_private_authenticated_and_no_clobber(tmp_path):
    checkpoint = make_checkpoint(KEY, [(1, "synthetic")])
    path = tmp_path / "checkpoint.json"
    publish(path, KEY, checkpoint)
    assert path.stat().st_mode & 0o777 == 0o600
    assert read_checkpoint(path, KEY) == checkpoint
    with pytest.raises(FileExistsError):
        publish(path, KEY, make_checkpoint(KEY, []))
    assert read_checkpoint(path, KEY) == checkpoint
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError):
        read_checkpoint(link, KEY)


def test_duplicate_and_oversized_snapshot_refused(monkeypatch):
    from scripts import audit_checkpoint as module

    with pytest.raises(ValueError, match="Duplicate"):
        make_checkpoint(KEY, [(1, "a"), (1, "b")])
    monkeypatch.setattr(module, "MAX_ROWS", 1)
    with pytest.raises(ValueError, match="oversized"):
        make_checkpoint(KEY, [(1, "a"), (2, "b")])
    monkeypatch.setattr(module, "MAX_ROW_BYTES", 1)
    with pytest.raises(ValueError, match="row exceeds"):
        make_checkpoint(KEY, [(1, "ab")])


def test_independent_anchor_rejects_valid_older_checkpoint(tmp_path):
    before = make_checkpoint(KEY, [(1, "a")])
    after = make_checkpoint(KEY, [(1, "a"), (2, "b")])
    path, anchor = tmp_path / "checkpoint.json", tmp_path / "anchor"
    publish(path, KEY, before)
    anchor.write_text(after["authentication"] + "\n")
    anchor.chmod(0o600)
    assert read_checkpoint(path, KEY) == before
    with pytest.raises(ValueError, match="custody anchor"):
        read_checkpoint(path, KEY, anchor_file=anchor)
    anchor.write_text(before["authentication"] + "\n")
    assert read_checkpoint(path, KEY, anchor_file=anchor) == before
    anchor.write_text("a" * 64 + "\n\n")
    with pytest.raises(ValueError):
        read_checkpoint(path, KEY, anchor_file=anchor)
