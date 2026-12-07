import shutil
import subprocess

import pytest

from scripts.wal_archive import archive, inspect_entry, restore


def gpg(*args):
    return subprocess.run(
        ["gpg", "--batch", *args], check=True, capture_output=True, timeout=30
    ).stdout


def test_wal_encryption_replay_conflict_and_rotation(tmp_path, monkeypatch, gpg_home_factory):
    if not shutil.which("gpg"):
        pytest.skip("GPG executable required")
    backup, recovery = gpg_home_factory("popify-backup-"), gpg_home_factory("popify-recovery-")
    root, restored = tmp_path / "wal", tmp_path / "restored"
    for folder in (root, restored):
        folder.mkdir(mode=0o700)
    monkeypatch.setenv("GNUPGHOME", str(recovery))
    gpg(
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        "",
        "--quick-generate-key",
        "Synthetic WAL <wal@example.test>",
        "rsa2048",
        "encr",
        "1d",
    )
    recipient = next(
        line.split(":")[9]
        for line in gpg("--with-colons", "--list-keys").decode().splitlines()
        if line.startswith("fpr:")
    )
    public = gpg("--export", recipient)
    pubfile = tmp_path / "public.gpg"
    pubfile.write_bytes(public)
    source = tmp_path / "source"
    source.write_bytes(b"synthetic WAL" * 100)
    source.chmod(0o600)
    name = "000000010000000000000001"
    with pytest.raises(ValueError, match="public keys"):
        archive(source, name, root, recipient, require_distinct_device=False)
    monkeypatch.setenv("GNUPGHOME", str(backup))
    gpg("--import", str(pubfile))
    receipt = archive(source, name, root, recipient, require_distinct_device=False)
    assert archive(source, name, root, recipient, require_distinct_device=False) == receipt
    assert inspect_entry(root, name) == receipt
    original = source.read_bytes()
    source.write_bytes(b"conflicting")
    with pytest.raises(ValueError, match="Conflicting"):
        archive(source, name, root, recipient, require_distinct_device=False)
    monkeypatch.setenv("GNUPGHOME", str(recovery))
    destination = restored / name
    restore(root, name, destination, receipt["ciphertext"]["sha256"])
    assert destination.read_bytes() == original
    with pytest.raises(FileExistsError):
        restore(root, name, destination, receipt["ciphertext"]["sha256"])
    with pytest.raises(ValueError, match="independently recorded"):
        restore(root, name, restored / "other", "0" * 64)
    with pytest.raises(ValueError, match="Invalid PostgreSQL archive name"):
        inspect_entry(root, "../outside")


def test_wal_receipt_duplicate_fields_rejected(tmp_path):
    import json

    name = "000000010000000000000001"
    root = tmp_path / "wal"
    root.mkdir(mode=0o700)
    entry = root / name
    entry.mkdir(mode=0o700)
    receipt = {
        "version": 1,
        "name": name,
        "recipient": "A" * 40,
        "source": {"bytes": 1, "sha256": "1" * 64},
        "ciphertext": {"bytes": 1, "sha256": "2" * 64},
    }
    path = entry / "receipt.json"
    path.write_text(json.dumps(receipt).replace('"version": 1', '"version": 1, "version": 1'))
    path.chmod(0o600)
    with pytest.raises(ValueError, match="Duplicate archive metadata"):
        inspect_entry(root, name)


def test_wal_restore_rejects_transient_ciphertext_before_decryption(tmp_path, monkeypatch):
    import hashlib
    import json
    from contextlib import contextmanager

    from scripts import wal_archive

    root, target = tmp_path / "wal", tmp_path / "restored"
    name = "000000010000000000000001"
    for folder in (root, target):
        folder.mkdir(mode=0o700)
    entry = root / name
    entry.mkdir(mode=0o700)
    path = entry / "segment.gpg"
    ciphertext = b"synthetic ciphertext"
    path.write_bytes(ciphertext)
    path.chmod(0o600)
    digest = hashlib.sha256(ciphertext).hexdigest()
    receipt = {
        "version": 1,
        "name": name,
        "recipient": "A" * 40,
        "source": {"bytes": 1, "sha256": "1" * 64},
        "ciphertext": {"bytes": len(ciphertext), "sha256": digest},
    }
    receipt_path = entry / "receipt.json"
    receipt_path.write_text(json.dumps(receipt))
    receipt_path.chmod(0o600)
    reader = wal_archive.private_reader
    calls = []

    @contextmanager
    def substituted(candidate):
        if candidate != path:
            with reader(candidate) as opened:
                yield opened
            return
        path.write_bytes(b"x" * len(ciphertext))
        try:
            with reader(candidate) as opened:
                yield opened
        finally:
            path.write_bytes(ciphertext)

    monkeypatch.setattr(wal_archive, "private_reader", substituted)
    monkeypatch.setattr(wal_archive, "command", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError, match="verified receipt"):
        restore(root, name, target / name, digest)
    assert not calls
    assert list(target.iterdir()) == []
    assert inspect_entry(root, name) == receipt
