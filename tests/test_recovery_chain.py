import hashlib
import json

import pytest

from scripts.archive_custody import copy_archive
from scripts.recovery_chain import (
    backup_range,
    replicate,
    seal,
    segment_names,
    verify_set,
)


def private_write(path, content):
    path.write_bytes(content)
    path.chmod(0o600)


def test_segment_range_exact_boundary_and_log_rollover():
    assert segment_names(1, "0/FF000000", "1/1000000", 2**24) == [
        "0000000100000000000000FF", "000000010000000100000000",
    ]
    assert segment_names(2, "0/1000000", "0/2000000", 2**24) == ["000000020000000000000001"]
    with pytest.raises(ValueError, match="segment count bound"):
        segment_names(1, "0/0", "10/0", 2**20)
    with pytest.raises(ValueError):
        segment_names(1, "0/0", "0/1", 3)


def sample(tmp_path):
    original, root, remote = (tmp_path / name for name in ("original", "local", "remote"))
    for directory in (original, root, remote):
        directory.mkdir(mode=0o700)
    (root / "wal").mkdir(mode=0o700)
    private_write(original / "base.gpg", b"synthetic ciphertext")
    copy_archive(original / "base.gpg", root, require_distinct_device=False)
    manifest = original / "backup_manifest"
    private_write(manifest, json.dumps({"WAL-Ranges": [{"Timeline": 1, "Start-LSN": "0/100000", "End-LSN": "0/180000"}]}).encode())
    names = backup_range(manifest, "0/300000", 2**20)[3]
    for name in names:
        entry = root / "wal" / name
        entry.mkdir(mode=0o700)
        data = name.encode()
        private_write(entry / "segment.gpg", data)
        receipt = {"version": 1, "name": name, "recipient": "A" * 40,
                   "source": {"bytes": 2**20, "sha256": "1" * 64},
                   "ciphertext": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}}
        private_write(entry / "receipt.json", json.dumps(receipt).encode())
    return root, manifest, remote / "recovery", names


def seal_sample(root, manifest):
    return seal(root, manifest, cluster="123", target="restore_here", target_lsn="0/300000",
                segment_size=2**20, base_recipient="B" * 40)


def test_complete_catalog_and_replication_replay(tmp_path):
    root, manifest, destination, names = sample(tmp_path)
    digest = seal_sample(root, manifest)
    assert seal_sample(root, manifest) == digest
    with pytest.raises(ValueError, match="independent"):
        replicate(root, destination, digest)
    verified = replicate(root, destination, digest, require_distinct_device=False)
    assert [item["name"] for item in verified["wal"]] == names
    assert replicate(root, destination, digest, require_distinct_device=False) == verified
    assert verify_set(destination, digest) == verified
    (destination / "wal" / names[0] / "segment.gpg").unlink()
    with pytest.raises(FileNotFoundError):
        verify_set(destination, digest)
    with pytest.raises(FileNotFoundError):
        replicate(root, destination, digest, require_distinct_device=False)
    assert verify_set(root, digest) == verified


def test_catalog_rejects_gap_tampering_and_early_target(tmp_path):
    root, manifest, _, names = sample(tmp_path)
    with pytest.raises(ValueError, match="precedes"):
        backup_range(manifest, "0/110000", 2**20)
    digest = seal_sample(root, manifest)
    catalog = root / "catalog.json"
    data = json.loads(catalog.read_bytes())
    data["wal"] = [data["wal"][0], data["wal"][0]]
    private_write(catalog, json.dumps(data).encode())
    with pytest.raises(ValueError, match="independent digest"):
        verify_set(root, digest)
    with pytest.raises(ValueError, match="Missing, duplicate"):
        verify_set(root, hashlib.sha256(catalog.read_bytes()).hexdigest())
    assert (root / "wal" / names[1]).exists()


def test_replication_interruption_never_publishes_partial_set(tmp_path, monkeypatch):
    from scripts import recovery_chain

    root, manifest, destination, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    original = recovery_chain.copy_private

    def interrupted(source, target):
        if source.name == "receipt.json":
            raise OSError("synthetic interrupted copy")
        original(source, target)

    monkeypatch.setattr(recovery_chain, "copy_private", interrupted)
    with pytest.raises(OSError):
        replicate(root, destination, digest, require_distinct_device=False)
    assert not destination.exists()
    monkeypatch.setattr(recovery_chain, "copy_private", original)
    assert replicate(root, destination, digest, require_distinct_device=False) == verify_set(root, digest)


def test_fork_names_include_both_versions_of_switch_segment_and_history():
    from scripts.recovery_chain import fork_names, parse_history

    history = parse_history(b"1\t0/280000\tno recovery target specified\n", 3)
    assert fork_names(1, "0/100000", "0/180000", "0/410000", 2**20, 3, history) == [
        "00000003.history", "000000010000000000000001", "000000010000000000000002",
        "000000030000000000000002", "000000030000000000000003", "000000030000000000000004",
    ]
    with pytest.raises(ValueError, match="not an ancestor"):
        fork_names(2, "0/100000", "0/180000", "0/410000", 2**20, 3, history)
    with pytest.raises(ValueError, match="predates"):
        fork_names(1, "0/100000", "0/300000", "0/410000", 2**20, 3, history)
    with pytest.raises(ValueError, match="follow"):
        fork_names(1, "0/100000", "0/180000", "0/280000", 2**20, 3, history)


def test_multifork_history_prefix_and_bounds():
    from scripts.recovery_chain import fork_names, parse_history

    history = parse_history(b"1 0/200000 first\n3 0/300000 second\n", 5)
    assert fork_names(1, "0/100000", "0/180000", "0/400000", 2**20, 5, history) == [
        "00000003.history", "00000005.history", "000000010000000000000001",
        "000000030000000000000002", "000000050000000000000003",
    ]
    for raw in (b"2 0/100000 absent-root\n", b"1 0/300000 x\n1 0/400000 y\n",
                b"1 0/300000 x\n3 0/200000 y\n", b"5 0/200000 x\n"):
        with pytest.raises(ValueError):
            parse_history(raw, 5)
