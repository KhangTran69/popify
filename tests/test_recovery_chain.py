import hashlib
import json

import pytest

from scripts import recovery_retention as retention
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
        "0000000100000000000000FF",
        "000000010000000100000000",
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
    private_write(
        manifest,
        json.dumps(
            {"WAL-Ranges": [{"Timeline": 1, "Start-LSN": "0/100000", "End-LSN": "0/180000"}]}
        ).encode(),
    )
    names = backup_range(manifest, "0/300000", 2**20)[3]
    for name in names:
        entry = root / "wal" / name
        entry.mkdir(mode=0o700)
        data = name.encode()
        private_write(entry / "segment.gpg", data)
        receipt = {
            "version": 1,
            "name": name,
            "recipient": "A" * 40,
            "source": {"bytes": 2**20, "sha256": "1" * 64},
            "ciphertext": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
        }
        private_write(entry / "receipt.json", json.dumps(receipt).encode())
    return root, manifest, remote / "recovery", names


def seal_sample(root, manifest):
    return seal(
        root,
        manifest,
        cluster="123",
        target="restore_here",
        target_lsn="0/300000",
        segment_size=2**20,
        base_recipient="B" * 40,
    )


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
    assert replicate(root, destination, digest, require_distinct_device=False) == verify_set(
        root, digest
    )


def test_fork_names_include_both_versions_of_switch_segment_and_history():
    from scripts.recovery_chain import fork_names, parse_history

    history = parse_history(b"1\t0/280000\tno recovery target specified\n", 3)
    assert fork_names(1, "0/100000", "0/180000", "0/410000", 2**20, 3, history) == [
        "00000003.history",
        "000000010000000000000001",
        "000000010000000000000002",
        "000000030000000000000002",
        "000000030000000000000003",
        "000000030000000000000004",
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
        "00000003.history",
        "00000005.history",
        "000000010000000000000001",
        "000000030000000000000002",
        "000000050000000000000003",
    ]
    for raw in (
        b"2 0/100000 absent-root\n",
        b"1 0/300000 x\n1 0/400000 y\n",
        b"1 0/300000 x\n3 0/200000 y\n",
        b"5 0/200000 x\n",
    ):
        with pytest.raises(ValueError):
            parse_history(raw, 5)


def fixture_sets(tmp_path):
    root, manifest, destination, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    replicate(root, destination, digest, require_distinct_device=False)
    return root, destination, digest


def test_dependency_plan_reports_keys_and_refuses_retirement(tmp_path):
    root, remote, digest = fixture_sets(tmp_path)
    entries = [{"id": "base", "catalog_sha256": digest, "copies": [str(root), str(remote)]}]
    result = retention.plan(entries, candidate_key="A" * 40, require_distinct_device=False)
    assert result["status"] == "verified"
    assert result["candidate_key_referenced_sets"] == 1
    assert result["registered_keys"] == 2
    assert result["key_retirement_authorized"] is False
    assert result["wal_deletion_authorized"] is False
    assert retention.plan(entries)["status"] == "attention"
    assert "A" * 40 not in json.dumps(result)
    entries[0]["copies"] = [str(root)]
    assert retention.plan(entries, require_distinct_device=False)["status"] == "attention"


def test_quarantine_is_reversible_and_never_deletes_ciphertext(tmp_path):
    root, remote, digest = fixture_sets(tmp_path)
    options = {"require_distinct_device": False}
    assert retention.quarantine(root, remote, digest, **options)["status"] == "eligible_quarantine"
    assert root.exists()
    assert (
        retention.quarantine(root, remote, digest, apply=True, **options)["status"] == "quarantined"
    )
    moved = root.with_name(".quarantine-" + root.name)
    assert moved.exists() and not root.exists()
    assert retention.quarantine(root, remote, digest, apply=True, **options)["applied"] is False
    assert (
        retention.quarantine(root, remote, digest, rollback=True, **options)["status"]
        == "eligible_rollback"
    )
    assert (
        retention.quarantine(root, remote, digest, rollback=True, apply=True, **options)["status"]
        == "active"
    )
    assert root.exists() and not moved.exists()


def test_quarantine_rejects_missing_survivor_and_competing_lock(tmp_path):
    from scripts.archive_lifecycle import custody_lock

    root, remote, digest = fixture_sets(tmp_path)
    with custody_lock(remote.parent), pytest.raises(BlockingIOError):
        retention.quarantine(root, remote, digest, apply=True, require_distinct_device=False)
    (remote / "base.gpg").unlink()
    with pytest.raises(FileNotFoundError):
        retention.quarantine(root, remote, digest, apply=True, require_distinct_device=False)
    assert root.exists()


def test_inventory_rejects_duplicate_copy(tmp_path):
    root, remote, digest = fixture_sets(tmp_path)
    path = tmp_path / "inventory.json"
    data = {
        "version": 1,
        "sets": [{"id": "base", "catalog_sha256": digest, "copies": [str(root), str(remote)]}],
    }
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    assert len(retention.read_inventory(path)) == 1
    data["sets"][0]["copies"].append(str(root))
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Duplicate"):
        retention.read_inventory(path)


def test_retention_conflicting_wal_and_shared_dependency_counts(tmp_path):
    root, remote, digest = fixture_sets(tmp_path)
    entries = [
        {"id": "first", "catalog_sha256": digest, "copies": [str(root)]},
        {"id": "second", "catalog_sha256": digest, "copies": [str(remote)]},
    ]
    result = retention.plan(entries, require_distinct_device=False)
    assert result["shared_wal_objects"] == 2 and result["shared_base_objects"] == 1
    catalog_path = remote / "catalog.json"
    catalog = json.loads(catalog_path.read_bytes())
    name = catalog["wal"][0]["name"]
    catalog["wal"][0]["source"]["sha256"] = "f" * 64
    receipt_path = remote / "wal" / name / "receipt.json"
    private_write(receipt_path, json.dumps(catalog["wal"][0]).encode())
    private_write(catalog_path, json.dumps(catalog).encode())
    entries[1]["catalog_sha256"] = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Conflicting WAL identity"):
        retention.plan(entries, require_distinct_device=False)


def test_opposing_quarantine_cannot_hide_both_copies(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root, remote, digest = fixture_sets(tmp_path)
    barrier = Barrier(2)

    def move(source, survivor):
        barrier.wait(timeout=5)
        try:
            return retention.quarantine(
                source, survivor, digest, apply=True, require_distinct_device=False
            )["status"]
        except (OSError, ValueError):
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(move, root, remote)
        second = pool.submit(move, remote, root)
        results = [first.result(timeout=10), second.result(timeout=10)]
    assert results.count("quarantined") <= 1
    assert root.exists() or remote.exists()
    for path in (root, remote):
        actual = path if path.exists() else path.with_name(".quarantine-" + path.name)
        verify_set(actual, digest)


def test_target_configuration_uses_exact_lsn_and_pauses(tmp_path):
    from scripts.recovery_chain import recovery_target_settings

    root, manifest, _, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    catalog = verify_set(root, digest)
    result = recovery_target_settings(catalog)
    assert result == (
        "recovery_target_lsn = '0/300000'\n"
        "recovery_target_timeline = '1'\n"
        "recovery_target_inclusive = false\n"
        "recovery_target_action = 'pause'\n"
    )
    assert "latest" not in result and "restore_here" not in result


def test_post_promotion_base_requires_full_ancestry_without_old_wal():
    from scripts.recovery_chain import parse_history, post_promotion_names

    history = parse_history(b"1 0/180000 first\n2 0/380000 second\n", 4)
    assert post_promotion_names(2, "0/200000", "0/280000", "0/480000", 2**20, 4, history) == [
        "00000002.history",
        "00000004.history",
        "000000020000000000000002",
        "000000020000000000000003",
        "000000040000000000000003",
        "000000040000000000000004",
    ]
    assert post_promotion_names(4, "0/400000", "0/480000", "0/500000", 2**20, 4, history) == [
        "00000002.history",
        "00000004.history",
        "000000040000000000000004",
    ]
    with pytest.raises(ValueError, match="before its timeline"):
        post_promotion_names(2, "0/100000", "0/280000", "0/480000", 2**20, 4, history)
    with pytest.raises(ValueError, match="selected ancestry"):
        post_promotion_names(3, "0/200000", "0/280000", "0/480000", 2**20, 4, history)


def test_seal_post_promotion_base_without_history_refused(tmp_path):
    root, manifest, _, _ = sample(tmp_path)
    private_write(
        manifest,
        json.dumps(
            {"WAL-Ranges": [{"Timeline": 2, "Start-LSN": "0/100000", "End-LSN": "0/180000"}]}
        ).encode(),
    )
    with pytest.raises(ValueError, match="Post-promotion base requires"):
        seal_sample(root, manifest)


def test_replication_refuses_concurrent_retention_and_nested_targets(tmp_path):
    from scripts.archive_lifecycle import custody_lock

    root, manifest, destination, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    with custody_lock(root.parent), pytest.raises(BlockingIOError):
        replicate(root, destination, digest, require_distinct_device=False)
    assert not destination.exists()
    with pytest.raises(ValueError, match="non-nested"):
        replicate(root, root / "child", digest, require_distinct_device=False)
    assert replicate(root, destination, digest, require_distinct_device=False) == verify_set(
        root, digest
    )


def test_nested_recovery_metadata_rejected_as_validation_error(tmp_path):
    from scripts.recovery_chain import load_private

    path = tmp_path / "deep.json"
    private_write(path, b"[" * 40 + b"0" + b"]" * 40)
    with pytest.raises(ValueError, match="nesting"):
        load_private(path, 10000)


def test_stack_catalog_binds_all_three_components(tmp_path, monkeypatch):
    from scripts.stack_recovery import seal as seal_stack
    from scripts.stack_recovery import verify_stack

    root, manifest, destination, _ = sample(tmp_path)
    # All synthetic receipts claim the same recipient; the test checks
    # identity binding, not encryption. Real GPG is exercised by Compose.
    for receipt in (root / "wal").glob("*/receipt.json"):
        data = json.loads(receipt.read_bytes())
        data["recipient"] = "B" * 40
        private_write(receipt, json.dumps(data).encode())
    pg_digest = seal_sample(root, manifest)
    stack = destination.parent / "stack"
    stack.mkdir(mode=0o700)
    replicate(root, stack / "postgres", pg_digest, require_distinct_device=False)
    source = tmp_path / "original" / "rotated.gpg"
    private_write(source, b"synthetic component")
    digests = {}
    for name in ("n8n", "configuration"):
        folder = stack / name
        folder.mkdir(mode=0o700)
        digests[name] = copy_archive(source, folder, require_distinct_device=False)["sha256"]
    digest = seal_stack(stack, pg_digest, digests["n8n"], digests["configuration"], "B" * 40)
    assert (
        seal_stack(stack, pg_digest, digests["n8n"], digests["configuration"], "B" * 40) == digest
    )
    assert verify_stack(stack, digest)["postgres_sha256"] == pg_digest

    # Exercise the complete custodian workflow without exposing private keys in
    # unit tests; the full-stack Compose test checks real GPG decryption.
    import os
    import subprocess

    from scripts import stack_recovery

    keyring = tmp_path / "replacement-keyring"
    keyring.mkdir(mode=0o700)
    seen = []
    monkeypatch.setattr(
        stack_recovery, "check_key_usability", lambda *args, **kwargs: seen.append("postgres")
    )

    fingerprint = b"B" * 40
    recipient_status = b"[GNUPG:] DECRYPTION_KEY " + fingerprint + b" " + fingerprint
    recipient_status += b" u\n[GNUPG:] DECRYPTION_OKAY\n"

    def decrypt(args, **kwargs):
        assert args[0] == "gpg"
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.PIPE
        assert args[args.index("--status-fd") + 1] == "2"
        assert kwargs["check"] is False and kwargs["timeout"] > 0
        part = ("n8n", "configuration")[len(seen) - 1]
        assert (
            os.fstat(kwargs["stdin"].fileno()).st_ino
            == (stack / part / "rotated.gpg").stat().st_ino
        )
        seen.append(part)
        return subprocess.CompletedProcess(args, 0, stderr=recipient_status)

    monkeypatch.setattr(stack_recovery.subprocess, "run", decrypt)
    assert stack_recovery.verify_stack_keys(stack, digest, keyring, budget_seconds=30) == {
        "status": "verified",
        "components": 3,
    }
    assert seen == ["postgres", "n8n", "configuration"]

    # Simulate replacement after the generation check but before decryption.
    from contextlib import contextmanager

    reader = stack_recovery.private_reader
    component = stack / "n8n" / "rotated.gpg"

    @contextmanager
    def substituted(path):
        if path != component:
            with reader(path) as opened:
                yield opened
            return
        original = path.read_bytes()
        private_write(path, b"x" * len(original))
        try:
            with reader(path) as opened:
                yield opened
        finally:
            private_write(path, original)

    seen.clear()
    monkeypatch.setattr(stack_recovery, "private_reader", substituted)
    with pytest.raises(ValueError, match="verified receipt"):
        stack_recovery.verify_stack_keys(stack, digest, keyring, budget_seconds=30)
    assert seen == ["postgres"]
    monkeypatch.setattr(stack_recovery, "private_reader", reader)
    with pytest.raises(ValueError, match="budget"):
        stack_recovery.verify_stack_keys(stack, digest, keyring, budget_seconds=0)

    def unavailable_key(args, **kwargs):
        raise subprocess.CalledProcessError(2, args)

    monkeypatch.setattr(stack_recovery.subprocess, "run", unavailable_key)
    with pytest.raises(subprocess.CalledProcessError):
        stack_recovery.verify_stack_keys(stack, digest, keyring, budget_seconds=30)

    def changing_ciphertext(args, **kwargs):
        private_write(stack / "n8n" / "rotated.gpg", b"modified during decryption")
        return subprocess.CompletedProcess(args, 0, stderr=recipient_status)

    monkeypatch.setattr(stack_recovery.subprocess, "run", changing_ciphertext)
    with pytest.raises(ValueError, match="changed during key verification"):
        stack_recovery.verify_stack_keys(stack, digest, keyring, budget_seconds=30)
    with pytest.raises(ValueError, match="does not match"):
        seal_stack(stack, pg_digest, digests["n8n"], digests["configuration"], "A" * 40)
    (stack / "n8n" / "rotated.gpg").unlink()
    with pytest.raises(FileNotFoundError):
        verify_stack(stack, digest)
    with pytest.raises(ValueError, match="independent digest"):
        verify_stack(stack, "a" * 64)


def test_seal_requires_complete_base_and_wal_receipts_before_publication(tmp_path, monkeypatch):
    from scripts import recovery_chain

    root = tmp_path / "set"
    root.mkdir(mode=0o700)
    manifest = tmp_path / "backup_manifest"
    manifest.write_bytes(b"synthetic")
    manifest.chmod(0o600)
    monkeypatch.setattr(
        recovery_chain,
        "backup_range",
        lambda *args: (1, "0/100", "0/200", ["000000010000000000000000"]),
    )
    monkeypatch.setattr(
        recovery_chain,
        "verify",
        lambda *args: (_ for _ in ()).throw(FileNotFoundError("private base")),
    )
    kwargs = {
        "cluster": "123",
        "target": "synthetic",
        "target_lsn": "0/300",
        "segment_size": 2**24,
        "base_recipient": "A" * 40,
    }
    with pytest.raises(ValueError, match="Required encrypted base or custody receipt missing"):
        recovery_chain.seal(root, manifest, **kwargs)
    assert not (root / "catalog.json").exists()
    monkeypatch.setattr(
        recovery_chain,
        "verify",
        lambda *args: {"version": 1, "archive": "base.gpg", "bytes": 123, "sha256": "a" * 64},
    )
    monkeypatch.setattr(
        recovery_chain,
        "inspect_entry",
        lambda *args: (_ for _ in ()).throw(FileNotFoundError("private WAL")),
    )
    with pytest.raises(ValueError, match="Required WAL entry directory missing"):
        recovery_chain.seal(root, manifest, **kwargs)
    assert not (root / "catalog.json").exists()
    folder = root / "wal" / "000000010000000000000000"
    folder.mkdir(parents=True, mode=0o700)
    with pytest.raises(ValueError, match="Required WAL custody receipt missing"):
        recovery_chain.seal(root, manifest, **kwargs)
    (folder / "receipt.json").write_bytes(b"synthetic")
    (folder / "receipt.json").chmod(0o600)
    with pytest.raises(ValueError, match="Required WAL ciphertext missing"):
        recovery_chain.seal(root, manifest, **kwargs)
    (folder / "segment.gpg").write_bytes(b"synthetic")
    (folder / "segment.gpg").chmod(0o600)
    with pytest.raises(ValueError, match="Required encrypted WAL or custody receipt missing"):
        recovery_chain.seal(root, manifest, **kwargs)
    assert not (root / "catalog.json").exists()


def test_recovery_catalog_checks_digest_of_parsed_snapshot(tmp_path, monkeypatch):
    from scripts import recovery_chain

    root, manifest, _, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    path = root / "catalog.json"
    original = path.read_bytes()
    changed = json.loads(original)
    changed["target"] = "different_restore_point"
    loader = recovery_chain.load_private

    def replace_during_read(candidate, limit, **kwargs):
        if candidate != path:
            return loader(candidate, limit, **kwargs)
        private_write(path, json.dumps(changed).encode())
        try:
            return loader(candidate, limit, **kwargs)
        finally:
            private_write(path, original)

    monkeypatch.setattr(recovery_chain, "load_private", replace_during_read)
    with pytest.raises(ValueError, match="independent digest"):
        verify_set(root, digest)
    assert path.read_bytes() == original
    monkeypatch.setattr(recovery_chain, "load_private", loader)
    assert verify_set(root, digest)["target"] == "restore_here"


def test_stack_catalog_checks_digest_of_parsed_snapshot(tmp_path, monkeypatch):
    from scripts import stack_recovery

    root, manifest, destination, _ = sample(tmp_path)
    for receipt in (root / "wal").glob("*/receipt.json"):
        data = json.loads(receipt.read_bytes())
        data["recipient"] = "B" * 40
        private_write(receipt, json.dumps(data).encode())
    pg_digest = seal_sample(root, manifest)
    stack = destination.parent / "stack"
    stack.mkdir(mode=0o700)
    replicate(root, stack / "postgres", pg_digest, require_distinct_device=False)
    digests = {}
    for name in ("n8n", "configuration"):
        source = tmp_path / "original" / "rotated.gpg"
        private_write(source, name.encode())
        folder = stack / name
        folder.mkdir(mode=0o700)
        digests[name] = copy_archive(source, folder, require_distinct_device=False)["sha256"]
    digest = stack_recovery.seal(
        stack, pg_digest, digests["n8n"], digests["configuration"], "B" * 40
    )
    path = stack / "stack.json"
    original = path.read_bytes()
    # Even a semantically equivalent snapshot must match the independently held bytes.
    changed = json.dumps(json.loads(original), indent=2).encode()
    loader = stack_recovery.load_private

    def replace_during_read(candidate, limit, **kwargs):
        if candidate != path:
            return loader(candidate, limit, **kwargs)
        private_write(path, changed)
        try:
            return loader(candidate, limit, **kwargs)
        finally:
            private_write(path, original)

    monkeypatch.setattr(stack_recovery, "load_private", replace_during_read)
    with pytest.raises(ValueError, match="independent digest"):
        stack_recovery.verify_stack(stack, digest)
    monkeypatch.setattr(stack_recovery, "load_private", loader)
    assert stack_recovery.verify_stack(stack, digest)["postgres_sha256"] == pg_digest


def test_postgres_key_check_rejects_transient_ciphertext_replacement(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from scripts import recovery_health

    root, manifest, _, _ = sample(tmp_path)
    digest = seal_sample(root, manifest)
    catalog = verify_set(root, digest)
    keyring = tmp_path / "keyring"
    keyring.mkdir(mode=0o700)
    reader = recovery_health.private_reader
    calls = []

    @contextmanager
    def substituted(path):
        original = path.read_bytes()
        private_write(path, b"x" * len(original))
        try:
            with reader(path) as opened:
                yield opened
        finally:
            private_write(path, original)

    monkeypatch.setattr(recovery_health, "private_reader", substituted)
    monkeypatch.setattr(recovery_health.subprocess, "run", lambda *a, **k: calls.append(a))
    with pytest.raises(ValueError, match="verified receipt"):
        recovery_health.check_key_usability(root, catalog, digest, keyring)
    assert not calls
    assert verify_set(root, digest) == catalog


def test_mutable_recovery_metadata_refuses_substitution_during_parse(tmp_path, monkeypatch):
    from scripts import recovery_chain

    path = tmp_path / "status.json"
    private_write(path, b'{"version":1}')
    original = recovery_chain.unique_json

    def substitute(raw):
        replacement = tmp_path / "replacement"
        private_write(replacement, raw)
        replacement.replace(path)
        return original(raw)

    monkeypatch.setattr(recovery_chain, "unique_json", substitute)
    with pytest.raises(ValueError, match="changed"):
        recovery_chain.load_private(path, 4096, single_link=True)
    monkeypatch.setattr(recovery_chain, "unique_json", original)
    assert recovery_chain.load_private(path, 4096, single_link=True) == {"version": 1}


def test_retention_inventory_requires_single_link_private_custody(tmp_path):
    import os

    root, remote, digest = fixture_sets(tmp_path)
    path = tmp_path / "inventory.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sets": [
                    {"id": "base", "catalog_sha256": digest, "copies": [str(root), str(remote)]}
                ],
            }
        )
    )
    path.chmod(0o600)
    os.link(path, tmp_path / "alias")
    with pytest.raises(ValueError, match="one filesystem link"):
        retention.read_inventory(path)
    (tmp_path / "alias").unlink()
    assert len(retention.read_inventory(path)) == 1
