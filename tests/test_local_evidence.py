import json
import os

import pytest

from scripts.local_evidence import read_scoped_json


def read(path):
    return read_scoped_json(path, 4096, json.loads)


def test_operator_evidence_requires_private_file_and_directory(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "evidence.json"
    path.write_text('{"scope":"operator_supplied"}')
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        read(path)
    path.chmod(0o600)
    assert read(path)["scope"] == "operator_supplied"
    tmp_path.chmod(0o755)
    try:
        with pytest.raises(ValueError, match="owner-only"):
            read(path)
    finally:
        tmp_path.chmod(0o700)
    alias = tmp_path / "hardlink"
    os.link(path, alias)
    with pytest.raises(ValueError, match="owner-only"):
        read(path)


def test_regular_synthetic_fixture_remains_compatible(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text('{"scope":"synthetic"}')
    path.chmod(0o644)
    assert read(path) == {"scope": "synthetic"}


def test_special_and_symlink_inputs_fail_without_blocking(tmp_path):
    source = tmp_path / "source.json"
    source.write_text('{"scope":"synthetic"}')
    link = tmp_path / "link.json"
    link.symlink_to(source)
    with pytest.raises(OSError):
        read(link)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        read(fifo)
    with pytest.raises(ValueError, match="regular file"):
        read(tmp_path)


def test_bounded_file_read_rejects_empty_and_oversize(tmp_path):
    path = tmp_path / "input.json"
    for content in (b"", b" " * 4097):
        path.write_bytes(content)
        with pytest.raises(ValueError, match="size"):
            read(path)


def test_operator_evidence_rejects_substituted_directory(tmp_path):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    path = parent / "evidence.json"
    path.write_text('{"scope":"operator_supplied"}')
    path.chmod(0o600)

    def parse(raw):
        parent.rename(tmp_path / "old")
        parent.mkdir(mode=0o700)
        return json.loads(raw)

    with pytest.raises((OSError, ValueError)):
        read_scoped_json(path, 4096, parse)


def test_operator_evidence_rejects_private_directory_symlink(tmp_path):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    path = parent / "evidence.json"
    path.write_text('{"scope":"operator_supplied"}')
    path.chmod(0o600)
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    with pytest.raises(ValueError, match="directory changed"):
        read(alias / path.name)


def test_operator_evidence_rejects_file_replacement_during_parse(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text('{"scope":"operator_supplied"}')
    path.chmod(0o600)

    def parse(raw):
        replacement = tmp_path / "replacement"
        replacement.write_bytes(raw)
        replacement.chmod(0o600)
        replacement.replace(path)
        return json.loads(raw)

    with pytest.raises(ValueError, match="changed"):
        read_scoped_json(path, 4096, parse)
