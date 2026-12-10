"""Bounded, stable local evidence inputs; never follow a final-file symlink."""

import os
import stat
from pathlib import Path


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_scoped_json(path, maximum, parse):
    """Keep synthetic fixtures compatible, require private operator-supplied inputs."""
    path = Path(path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("Evidence input must be a regular file")
            if not 0 < before.st_size <= maximum:
                raise ValueError("Evidence exceeds input size bound or is empty")
            with os.fdopen(fd, "rb", closefd=False) as source:
                raw = source.read(maximum + 1)
            after = os.fstat(fd)
            if (
                len(raw) != before.st_size
                or len(raw) > maximum
                or fingerprint(before) != fingerprint(after)
            ):
                raise ValueError("Evidence input changed while reading")
            data = parse(raw)
            if isinstance(data, dict) and data.get("scope") == "operator_supplied":
                parent = os.fstat(directory)
                if (
                    before.st_uid != os.geteuid()
                    or parent.st_uid != os.geteuid()
                    or before.st_mode & 0o077
                    or parent.st_mode & 0o077
                    or before.st_nlink != 1
                ):
                    raise ValueError("Operator evidence requires private owner-only custody")
            return data
        finally:
            os.close(fd)
    finally:
        os.close(directory)
