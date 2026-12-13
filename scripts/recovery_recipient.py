"""Verify successful GPG decryption used the selected recovery recipient."""

import re
import subprocess

FINGERPRINT = re.compile(rb"[0-9A-F]{40}")
KEY_STATUS = b"[GNUPG:] DECRYPTION_KEY "
SUCCESS_STATUS = b"[GNUPG:] DECRYPTION_OKAY"


def require_recipient(status, recipient):
    """Match the actual decryption subkey or its primary fingerprint."""
    if not isinstance(recipient, str):
        raise ValueError("Invalid selected recovery recipient")
    try:
        expected = recipient.encode("ascii")
    except UnicodeError:
        raise ValueError("Invalid selected recovery recipient") from None
    if not FINGERPRINT.fullmatch(expected):
        raise ValueError("Invalid selected recovery recipient")
    rows = status.splitlines()
    keys = [row[len(KEY_STATUS) :].split() for row in rows if row.startswith(KEY_STATUS)]
    if (
        len(keys) != 1
        or len(keys[0]) != 3
        or not all(FINGERPRINT.fullmatch(value) for value in keys[0][:2])
        or expected not in keys[0][:2]
        or rows.count(SUCCESS_STATUS) != 1
    ):
        raise ValueError("Selected recovery recipient was not verified")


def decrypt_for_recipient(source, keyring, recipient, *, timeout):
    """Discard plaintext; never return or print the raw key/status output."""
    result = subprocess.run(
        [
            "gpg",
            "--homedir",
            str(keyring),
            "--batch",
            "--no-tty",
            "--pinentry-mode",
            "error",
            "--no-auto-key-retrieve",
            "--status-fd",
            "2",
            "--quiet",
            "--decrypt",
        ],
        stdin=source,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )
    if result.returncode:
        raise ValueError("Selected recovery decryption failed")
    require_recipient(result.stderr, recipient)
