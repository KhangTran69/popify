"""Recovery recipient verification, including real disposable GPG decryption."""

import shutil
import subprocess

import pytest

from scripts.recovery_recipient import decrypt_for_recipient, require_recipient

PRIMARY = b"A" * 40
SUBKEY = b"B" * 40
OTHER = b"C" * 40


def status(subkey=SUBKEY, primary=PRIMARY):
    return b"[GNUPG:] DECRYPTION_KEY " + subkey + b" " + primary + b" u\n[GNUPG:] DECRYPTION_OKAY\n"


def test_selected_primary_or_actual_encryption_subkey_is_required():
    require_recipient(status(), PRIMARY.decode())
    require_recipient(status(), SUBKEY.decode())
    with pytest.raises(ValueError):
        require_recipient(status(), OTHER.decode())


@pytest.mark.parametrize("raw", [b"", status() + status(), status().splitlines()[0], status(b"X")])
def test_missing_ambiguous_or_invalid_decryption_status_is_rejected(raw):
    with pytest.raises(ValueError):
        require_recipient(raw, PRIMARY.decode())


@pytest.mark.skipif(shutil.which("gpg") is None, reason="GnuPG is not installed")
def test_keyring_with_other_valid_secret_cannot_validate_selected_recipient(tmp_path):
    keyring = tmp_path / "keys"
    keyring.mkdir(mode=0o700)

    def gpg(*args, **kwargs):
        return subprocess.run(
            ["gpg", "--homedir", str(keyring), "--batch", *args],
            check=True,
            capture_output=True,
            timeout=30,
            **kwargs,
        ).stdout

    try:
        for name in ("First", "Second"):
            gpg(
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                "--quick-generate-key",
                f"Synthetic {name} <{name.lower()}@example.test>",
                "rsa2048",
                "encr",
                "1d",
            )
        first = next(
            row.split(":")[9]
            for row in gpg("--with-colons", "--list-keys", "first@example.test")
            .decode()
            .splitlines()
            if row.startswith("fpr:")
        )
        second = next(
            row.split(":")[9]
            for row in gpg("--with-colons", "--list-keys", "second@example.test")
            .decode()
            .splitlines()
            if row.startswith("fpr:")
        )
        archive = tmp_path / "fixture.gpg"
        gpg(
            "--trust-model",
            "always",
            "--recipient",
            first,
            "--encrypt",
            "--output",
            str(archive),
            input=b"synthetic recovery fixture",
        )
        with archive.open("rb") as source:
            decrypt_for_recipient(source, keyring, first, timeout=30)
        with archive.open("rb") as source, pytest.raises(ValueError, match="recipient"):
            decrypt_for_recipient(source, keyring, second, timeout=30)
    finally:
        subprocess.run(
            ["gpgconf", "--homedir", str(keyring), "--kill", "all"],
            check=False,
            capture_output=True,
            timeout=10,
        )
