"""Shared test infrastructure for the isolated in-memory database."""

import shutil
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.db import Base, get_db

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(engine)


def override_db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()


main.app.dependency_overrides[get_db] = override_db
client = TestClient(main.app)


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    client.cookies.clear()
    yield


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
