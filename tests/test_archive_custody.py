import json
import os

import pytest

from scripts.archive_custody import copy_archive, inventory, manifest_path, verify


def setup_archive(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "offsite"
    source.mkdir(mode=0o700)
    target.mkdir(mode=0o700)
    archive = source / "backup.gpg"
    archive.write_bytes(b"synthetic ciphertext" * 100)
    archive.chmod(0o600)
    return archive, target


def test_independent_store_copy_replay_and_source_loss(tmp_path):
    source, target = setup_archive(tmp_path)
    with pytest.raises(ValueError, match="independently mounted"):
        copy_archive(source, target)
    receipt = copy_archive(source, target, require_distinct_device=False)
    copied = target / source.name
    inode = copied.stat().st_ino
    assert copy_archive(source, target, require_distinct_device=False) == receipt
    assert copied.stat().st_ino == inode
    source.unlink()
    assert verify(copied, receipt["sha256"]) == receipt
    assert copied.stat().st_mode & 0o777 == 0o600


def test_interrupted_publication_is_recoverable_without_overwrite(tmp_path, monkeypatch):
    from scripts import archive_custody as custody

    source, target = setup_archive(tmp_path)
    publish = custody.publish_manifest

    def interrupted(*args):
        raise OSError("synthetic interruption")

    monkeypatch.setattr(custody, "publish_manifest", interrupted)
    with pytest.raises(OSError):
        copy_archive(source, target, require_distinct_device=False)
    copied = target / source.name
    inode = copied.stat().st_ino
    with pytest.raises(FileNotFoundError):
        verify(copied)
    assert inventory(target, older_than_days=30)["invalid_or_incomplete"] == 1
    monkeypatch.setattr(custody, "publish_manifest", publish)
    receipt = copy_archive(source, target, require_distinct_device=False)
    assert copied.stat().st_ino == inode
    assert verify(copied, receipt["sha256"]) == receipt


def test_conflict_tampering_and_retention_inventory(tmp_path):
    source, target = setup_archive(tmp_path)
    receipt = copy_archive(source, target, require_distinct_device=False)
    copied = target / source.name
    manifest = manifest_path(copied)
    os.utime(manifest, (1000, 1000))
    assert inventory(target, older_than_days=1, now=100000)["older_than_threshold"] == 1
    with pytest.raises(ValueError, match="independently recorded"):
        verify(copied, "0" * 64)
    original = copied.read_bytes()
    source.write_bytes(b"different backup")
    with pytest.raises(ValueError, match="Conflicting"):
        copy_archive(source, target, require_distinct_device=False)
    assert copied.read_bytes() == original
    copied.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="integrity"):
        verify(copied, receipt["sha256"])
    assert inventory(target, older_than_days=1)["invalid_or_incomplete"] == 1
    assert json.loads(manifest.read_text()) == receipt


def test_unsafe_files_and_missing_manifest_are_rejected(tmp_path):
    source, target = setup_archive(tmp_path)
    source.chmod(0o644)
    with pytest.raises(ValueError):
        copy_archive(source, target, require_distinct_device=False)
    source.chmod(0o600)
    alias = source.parent / "alias.gpg"
    alias.symlink_to(source)
    with pytest.raises(OSError):
        copy_archive(alias, target, require_distinct_device=False)
    fifo = source.parent / "fifo.gpg"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError):
        copy_archive(fifo, target, require_distinct_device=False)
    assert list(target.iterdir()) == []


def test_manifest_duplicate_fields_and_size_bound(tmp_path):
    from scripts.archive_custody import read_digest

    source, target = setup_archive(tmp_path)
    receipt = copy_archive(source, target, require_distinct_device=False)
    manifest = manifest_path(target / source.name)
    original = manifest.read_text()
    manifest.write_text(original.replace('"version": 1', '"version": 1, "version": 1'))
    with pytest.raises(ValueError, match="Duplicate archive metadata"):
        verify(target / source.name, receipt["sha256"])
    with pytest.raises(ValueError, match="size bound"):
        read_digest(source, maximum_bytes=1)


def test_custody_directory_identity_change_refuses_ack(tmp_path):
    from scripts.archive_custody import private_dir, require_same_directory

    _, target = setup_archive(tmp_path)
    original = private_dir(target)
    target.rename(target.with_name("old-target"))
    target.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="directory identity changed"):
        require_same_directory(target, original)
