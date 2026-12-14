import os
import shutil
import subprocess

import pytest

from scripts.archive_custody import copy_archive, manifest_path, verify
from scripts.archive_lifecycle import custody_lock, prune_redundant, rotate


def copies(tmp_path):
    original, local, remote = [tmp_path / name for name in ("original", "local", "remote")]
    for folder in (original, local, remote):
        folder.mkdir(mode=0o700)
    source = original / "backup.gpg"
    source.write_bytes(b"synthetic ciphertext")
    source.chmod(0o600)
    receipt = copy_archive(source, local, require_distinct_device=False)
    copy_archive(source, remote, require_distinct_device=False)
    os.utime(manifest_path(local / source.name), (1000, 1000))
    return local / source.name, remote / source.name, receipt["sha256"]


def test_prune_requires_verified_survivor_and_dry_run(tmp_path):
    local, remote, digest = copies(tmp_path)
    with pytest.raises(ValueError, match="independently mounted"):
        prune_redundant(local, remote, digest, minimum_receipt_age_days=1, now=100000)
    options = {"minimum_receipt_age_days": 1, "now": 100000, "require_distinct_device": False}
    assert prune_redundant(local, remote, digest, **options)["status"] == "eligible"
    assert local.exists() and remote.exists()
    remote.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="integrity"):
        prune_redundant(local, remote, digest, apply=True, **options)
    assert local.exists() and manifest_path(local).exists()


def test_prune_recovers_after_ciphertext_unlink(tmp_path):
    local, remote, digest = copies(tmp_path)
    options = {"minimum_receipt_age_days": 1, "now": 100000, "require_distinct_device": False}
    local.unlink()
    assert prune_redundant(local, remote, digest, **options)["status"] == "interrupted_cleanup"
    assert prune_redundant(local, remote, digest, apply=True, **options)["status"] == "pruned"
    assert not manifest_path(local).exists()
    assert verify(remote, digest)["sha256"] == digest
    assert (
        prune_redundant(local, remote, digest, apply=True, **options)["status"] == "already_absent"
    )


def test_prune_does_not_remove_young_or_hardlinked_copy(tmp_path):
    local, remote, digest = copies(tmp_path)
    options = {"minimum_receipt_age_days": 1, "require_distinct_device": False}
    with pytest.raises(ValueError, match="minimum age"):
        prune_redundant(local, remote, digest, apply=True, now=1001, **options)
    remote.unlink()
    os.link(local, remote)
    with pytest.raises(ValueError, match="independent copy"):
        prune_redundant(local, remote, digest, apply=True, now=100000, **options)
    assert local.exists() and remote.exists()


def gpg(home, *args, input_bytes=None):
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", *args],
        input=input_bytes,
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def key(home, label):
    gpg(
        home,
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        "",
        "--quick-generate-key",
        f"Synthetic {label} <{label}@example.test>",
        "rsa2048",
        "encr",
        "1d",
    )
    return next(
        line.split(":")[9]
        for line in gpg(home, "--with-colons", "--list-keys").decode().splitlines()
        if line.startswith("fpr:")
    )


def test_rotation_real_keys_replay_and_independent_decryption(tmp_path, gpg_home_factory):
    if not shutil.which("gpg"):
        pytest.skip("GPG executable required")
    old, new, public = (
        gpg_home_factory(prefix) for prefix in ("popify-old-", "popify-new-", "popify-public-")
    )
    original, custody, destination = [tmp_path / name for name in ("source", "custody", "rotated")]
    for folder in (original, custody, destination):
        folder.mkdir(mode=0o700)
    old_recipient, new_recipient = key(old, "old"), key(new, "new")
    gpg(public, "--import", input_bytes=gpg(new, "--export", new_recipient))
    plaintext = b"synthetic backup contents" * 100
    raw = original / "backup.gpg"
    raw.write_bytes(
        gpg(
            old,
            "--trust-model",
            "always",
            "--recipient",
            old_recipient,
            "--encrypt",
            input_bytes=plaintext,
        )
    )
    raw.chmod(0o600)
    receipt = copy_archive(raw, custody, require_distinct_device=False)
    source = custody / raw.name
    with pytest.raises(ValueError, match="only public keys"):
        rotate(source, receipt["sha256"], destination, "version-2", old, new, new_recipient)
    # The new recovery key cannot decrypt the old ciphertext. A failed
    # streamed rotation must leave neither a published replacement nor a
    # damaged original.
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        rotate(source, receipt["sha256"], destination, "failed-version", new, public, new_recipient)
    assert not (destination / "failed-version").exists()
    assert verify(source, receipt["sha256"]) == receipt
    result = rotate(source, receipt["sha256"], destination, "version-2", old, public, new_recipient)
    archive = destination / "version-2" / "rotated.gpg"
    assert gpg(new, "--decrypt", str(archive)) == plaintext
    with pytest.raises(subprocess.CalledProcessError):
        gpg(old, "--decrypt", str(archive))
    assert verify(source, receipt["sha256"]) == receipt
    assert (
        rotate(source, receipt["sha256"], destination, "version-2", old, public, new_recipient)
        == result
    )
    assert {p.name for p in (destination / "version-2").iterdir()} == {
        "rotated.gpg",
        "rotated.gpg.manifest.json",
        "rotation.json",
    }
    with pytest.raises(ValueError, match="independently recorded"):
        rotate(source, "0" * 64, destination, "other", old, public, new_recipient)


def test_prune_cannot_run_while_retained_store_is_locked(tmp_path):
    local, remote, digest = copies(tmp_path)
    with custody_lock(remote.parent), pytest.raises(BlockingIOError):
        prune_redundant(
            local,
            remote,
            digest,
            minimum_receipt_age_days=1,
            now=100000,
            require_distinct_device=False,
            apply=True,
        )
    assert verify(local, digest) == verify(remote, digest)


def test_opposing_prune_requests_cannot_remove_both_copies(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    local, remote, digest = copies(tmp_path)
    os.utime(manifest_path(remote), (1000, 1000))
    barrier = Barrier(2)

    def remove(source, retained):
        barrier.wait(timeout=5)
        try:
            return prune_redundant(
                source,
                retained,
                digest,
                minimum_receipt_age_days=1,
                now=100000,
                require_distinct_device=False,
                apply=True,
            )["status"]
        except (OSError, ValueError):
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        forward = pool.submit(remove, local, remote)
        reverse = pool.submit(remove, remote, local)
        outcomes = [forward.result(timeout=10), reverse.result(timeout=10)]
    assert outcomes.count("pruned") <= 1
    surviving = [path for path in (local, remote) if path.exists()]
    assert surviving
    for path in surviving:
        assert verify(path, digest)["sha256"] == digest


def test_prune_refuses_recovery_set_base_even_with_verified_copy(tmp_path):
    local, remote, digest = copies(tmp_path)
    # A catalog can be incomplete or damaged; the mere presence of its
    # reserved name prevents component-level pruning.
    (local.parent / "catalog.json").touch(mode=0o600)
    with pytest.raises(ValueError, match="Recovery-set components"):
        prune_redundant(
            local,
            remote,
            digest,
            minimum_receipt_age_days=1,
            now=100000,
            require_distinct_device=False,
            apply=True,
        )
    assert verify(local, digest) == verify(remote, digest)


def test_failed_complete_rotation_never_publishes_partial_set(tmp_path, monkeypatch):
    from scripts import recovery_rotation
    from scripts.recovery_chain import write_private

    original, destination, old, public = [
        tmp_path / name for name in ("original", "destination", "old", "public")
    ]
    for folder in (original, destination, old, public):
        folder.mkdir(mode=0o700)
    # Inject failure after the first successfully staged object. The real GPG
    # pipeline is covered separately and the real fork drill rotates all objects.
    catalog = {
        "base": {"sha256": "a" * 64},
        "wal": [{"name": "000000010000000000000001", "ciphertext": {"sha256": "b" * 64}}],
    }
    monkeypatch.setattr(recovery_rotation, "verify_set", lambda *args: catalog)
    monkeypatch.setattr(recovery_rotation, "gpg_check", lambda *args: b"")

    def fail_after_base(source, target, *args):
        if source.name != "base.gpg":
            raise OSError("synthetic interrupted WAL rotation")
        target.write_bytes(b"ciphertext")
        target.chmod(0o600)
        return {"bytes": 10, "sha256": "c" * 64}

    monkeypatch.setattr(recovery_rotation, "stream_reencrypt", fail_after_base)
    monkeypatch.setattr(
        recovery_rotation,
        "publish_manifest",
        lambda path, data: write_private(path.with_suffix(".json"), data),
    )
    with pytest.raises(OSError):
        recovery_rotation.rotate_set(original, destination / "new", "d" * 64, old, public, "E" * 40)
    assert not (destination / "new").exists()
    assert not list(destination.glob(".set-rotation-*"))


def test_custody_lock_rejects_shared_inode(tmp_path):
    lock = tmp_path / ".lifecycle.lock"
    lock.touch(mode=0o600)
    alias = tmp_path / "alias"
    os.link(lock, alias)
    with pytest.raises(ValueError, match="custody lock"), custody_lock(tmp_path):
        pytest.fail("shared lock must not authorize a custody operation")
    assert lock.samefile(alias)


def test_custody_lock_rejects_replacement_during_acquisition(tmp_path, monkeypatch):
    from scripts import archive_lifecycle

    original = archive_lifecycle.fcntl.flock
    lock = tmp_path / ".lifecycle.lock"

    def replaced(fd, operation):
        original(fd, operation)
        lock.rename(tmp_path / "old-lock")
        lock.touch(mode=0o600)

    monkeypatch.setattr(archive_lifecycle.fcntl, "flock", replaced)
    with pytest.raises(ValueError, match="replaced custody lock"), custody_lock(tmp_path):
        pytest.fail("replaced lock must not authorize a custody operation")
    assert not lock.samefile(tmp_path / "old-lock")


def test_custody_lock_reports_replacement_during_operation(tmp_path):
    lock = tmp_path / ".lifecycle.lock"
    with pytest.raises(ValueError, match="replaced custody lock"), custody_lock(tmp_path):
        lock.rename(tmp_path / "old-lock")
        lock.touch(mode=0o600)


def test_prune_rechecks_copy_identity_after_survivor_verification(tmp_path, monkeypatch):
    from scripts import archive_lifecycle

    local, remote, digest = copies(tmp_path)
    original = archive_lifecycle.verify
    calls = 0

    def replace_copy(path, expected):
        nonlocal calls
        result = original(path, expected)
        if path == remote:
            calls += 1
            if calls == 2:
                local.rename(local.with_name("saved.gpg"))
                local.write_bytes(b"new synthetic copy")
                local.chmod(0o600)
        return result

    monkeypatch.setattr(archive_lifecycle, "verify", replace_copy)
    with pytest.raises(ValueError, match="copy changed"):
        prune_redundant(
            local,
            remote,
            digest,
            minimum_receipt_age_days=1,
            now=100000,
            require_distinct_device=False,
            apply=True,
        )
    assert local.read_bytes() == b"new synthetic copy"
    assert local.with_name("saved.gpg").exists()
    assert manifest_path(local).exists()
    assert original(remote, digest)["sha256"] == digest


def test_rotation_refuses_competing_source_lifecycle_lock(tmp_path, monkeypatch):
    from scripts import archive_lifecycle

    local, _, digest = copies(tmp_path)
    destination, old, public = (tmp_path / name for name in ("rotated", "old", "public"))
    for folder in (destination, old, public):
        folder.mkdir(mode=0o700)
    monkeypatch.setattr(archive_lifecycle, "gpg_check", lambda *_: b"")
    with custody_lock(local.parent), pytest.raises(BlockingIOError):
        rotate(local, digest, destination, "new", old, public, "A" * 40)
    assert verify(local, digest)["sha256"] == digest
    assert not (destination / "new").exists()


def test_rotation_receipt_rejects_duplicate_fields_and_multiple_links(tmp_path):
    from scripts.archive_lifecycle import verify_rotation

    entry = tmp_path / "rotation"
    entry.mkdir(mode=0o700)
    receipt = entry / "rotation.json"
    receipt.write_text('{"version":1,"version":1}')
    receipt.chmod(0o600)
    with pytest.raises(ValueError, match="Duplicate"):
        verify_rotation(entry, "a" * 64, "B" * 40)
    os.link(receipt, tmp_path / "alias")
    with pytest.raises(ValueError, match="one filesystem link"):
        verify_rotation(entry, "a" * 64, "B" * 40)


def test_prune_refuses_retained_copy_substitution_after_verification(tmp_path, monkeypatch):
    from scripts import archive_lifecycle

    local, remote, digest = copies(tmp_path)
    original = archive_lifecycle.verify
    calls = 0

    def replace_retained(path, expected):
        nonlocal calls
        result = original(path, expected)
        if path == remote:
            calls += 1
            if calls == 2:
                remote.rename(remote.with_name("saved.gpg"))
                remote.write_bytes(b"new synthetic copy")
                remote.chmod(0o600)
        return result

    monkeypatch.setattr(archive_lifecycle, "verify", replace_retained)
    with pytest.raises(ValueError, match="Retained copy changed"):
        prune_redundant(
            local,
            remote,
            digest,
            minimum_receipt_age_days=1,
            now=100000,
            require_distinct_device=False,
            apply=True,
        )
    assert original(local, digest)["sha256"] == digest
    assert manifest_path(local).exists()
    assert remote.with_name("saved.gpg").exists()
