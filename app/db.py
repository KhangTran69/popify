from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

connect_args = (
    {"check_same_thread": False}
    if settings.database_url.startswith("sqlite")
    else {"connect_timeout": 5}
    if settings.database_url.startswith("postgresql")
    else {}
)
engine = create_engine(
    settings.database_url,
    future=True,
    connect_args=connect_args,
    hide_parameters=True,
    pool_pre_ping=not settings.database_url.startswith("sqlite"),
    **({"pool_timeout": 5} if settings.database_url.startswith("postgresql") else {}),
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def bound_transaction_lock_wait(db):
    """Limit database lock contention per transaction, not statement runtime."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '3s'"))


def configure_monitor_transaction(db):
    """Take one read-only snapshot and bound individual database operations."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout = '5s'"))
        db.execute(text("SET LOCAL lock_timeout = '2s'"))


# Existing worker call sites share the same transaction-local policy.
bound_worker_lock_wait = bound_transaction_lock_wait
