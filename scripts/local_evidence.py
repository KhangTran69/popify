"""Bounded, stable local evidence inputs; never follow a final-file symlink."""

import os
import stat
from pathlib import Path


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def directory_identity(info):
    return info.st_dev, info.st_ino


def private_custody(file_info, directory_info):
    if (
        not stat.S_ISDIR(directory_info.st_mode)
        or file_info.st_uid != os.geteuid()
        or directory_info.st_uid != os.geteuid()
        or file_info.st_mode & 0o077
        or directory_info.st_mode & 0o077
        or file_info.st_nlink != 1
    ):
        raise ValueError(
            "Operator evidence requires private owner-only custody and one filesystem link"
        )


def read_bounded(path, maximum, parse, *, private=False):
    """Read and parse one stable file; reject substituted names and private directories."""
    path = Path(path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parent = os.fstat(directory)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("Evidence input must be a regular file")
            if not 0 < before.st_size <= maximum:
                raise ValueError("Evidence exceeds input size bound or is empty")
            if private:
                private_custody(before, parent)
            with os.fdopen(fd, "rb", closefd=False) as source:
                raw = source.read(maximum + 1)
            if len(raw) != before.st_size or len(raw) > maximum:
                raise ValueError("Evidence input changed while reading")
            data = parse(raw)
            private = private or (
                isinstance(data, dict) and data.get("scope") == "operator_supplied"
            )
            after = os.fstat(fd)
            named = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            named_parent = path.parent.stat(follow_symlinks=not private)
            if (
                fingerprint(before) != fingerprint(after)
                or fingerprint(after) != fingerprint(named)
                or directory_identity(parent) != directory_identity(named_parent)
                or not stat.S_ISDIR(named_parent.st_mode)
            ):
                raise ValueError("Evidence input or directory changed while reading")
            if private:
                private_custody(before, parent)
                private_custody(after, os.fstat(directory))
                private_custody(named, named_parent)
            return data
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def read_scoped_json(path, maximum, parse):
    """Keep synthetic fixtures compatible, require private operator-supplied inputs."""
    return read_bounded(path, maximum, parse)


def read_private_bytes(path, maximum):
    """Read a private, single-link file with stable directory and file identities."""
    return read_bounded(path, maximum, lambda raw: raw, private=True)
