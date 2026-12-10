"""Start the API with legacy migration startup or an explicitly restricted runtime."""

import os
import sys

from app.config import settings, validate_runtime_configuration
from app.db import engine
from scripts.migrate import migrate_for_startup


def main():
    validate_runtime_configuration(settings, engine.dialect.name, os.environ)
    if not settings.require_restricted_runtime:
        migrate_for_startup(engine)
    # Restricted mode never receives or uses the migration owner's connection.
    # The application's lifespan independently checks the ledger and effective grants.
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
            "--no-access-log",
        ],
    )


if __name__ == "__main__":
    main()
