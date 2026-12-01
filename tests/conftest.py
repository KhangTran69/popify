import shutil
import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def gpg_home_factory():
    """GPG keyrings under a short path; macOS caps UNIX socket paths at ~104 bytes."""
    created = []

    def make(prefix="popify-gpg-"):
        home = Path(tempfile.mkdtemp(prefix=prefix))
        created.append(home)
        return home

    yield make
    for home in created:
        shutil.rmtree(home, ignore_errors=True)
