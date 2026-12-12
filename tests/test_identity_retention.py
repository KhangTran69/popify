from datetime import timedelta

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.db import Base
from app.identity import purge_expired_identity
from app.models import Audit, LoginBucket, OperatorAccount, OperatorSession, utcnow
from scripts.privacy_inventory import inventory


def test_only_expired_identity_artifacts_are_removed():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    with Session(engine) as db:
        account = OperatorAccount(
            username="synthetic", role="admin", password_hash="not-a-real-hash"
        )
        db.add(account)
        db.flush()
        for key, offset in (("expired", -1), ("active", 1)):
            expiry = now + timedelta(minutes=offset)
            db.add(OperatorSession(token_hash=key, account_id=account.id, expires_at=expiry))
            db.add(LoginBucket(key=key, failures=1, expires_at=expiry))
        db.add(
            Audit(
                entity_type="operator",
                entity_id=account.id,
                event="synthetic",
                correlation_id="synthetic",
            )
        )
        db.commit()
        counts = {"expired_sessions": 1, "expired_login_buckets": 1}
        assert purge_expired_identity(db, now=now) == counts
        assert inventory(db, 30)["authentication_artifacts"] == counts
        assert db.get(OperatorSession, "expired") is not None
        assert purge_expired_identity(db, apply=True, now=now) == counts
        assert db.get(OperatorSession, "expired") is None
        assert db.get(LoginBucket, "expired") is None
        assert db.get(OperatorSession, "active") is not None
        assert db.get(LoginBucket, "active") is not None
        assert db.scalar(select(func.count()).select_from(OperatorAccount)) == 1
        assert db.scalar(select(func.count()).select_from(Audit)) == 1
        assert purge_expired_identity(db, apply=True, now=now) == {
            "expired_sessions": 0,
            "expired_login_buckets": 0,
        }
    engine.dispose()


def test_global_session_revocation_is_audited_and_preserves_login_budgets():
    from app.identity import revoke_all_operator_sessions

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        now = utcnow()
        for name in ("synthetic-admin", "synthetic-support"):
            account = OperatorAccount(
                username=name, role="admin", password_hash="synthetic", active=True
            )
            db.add(account)
            db.flush()
            for index in range(2):
                db.add(
                    OperatorSession(
                        token_hash=f"{name}-{index}",
                        account_id=account.id,
                        expires_at=now + timedelta(minutes=1),
                    )
                )
        db.add(
            LoginBucket(key="synthetic-budget", failures=4, expires_at=now + timedelta(minutes=1))
        )
        db.commit()
        expected = {"affected_accounts": 2, "sessions": 4}
        assert revoke_all_operator_sessions(db, reason="policy_change") == expected
        assert db.scalar(select(func.count()).select_from(OperatorSession)) == 4
        assert db.scalar(select(func.count()).select_from(Audit)) == 0
        assert revoke_all_operator_sessions(db, reason="policy_change", apply=True) == expected
        assert db.scalar(select(func.count()).select_from(OperatorSession)) == 0
        assert db.scalar(select(func.count()).select_from(OperatorAccount)) == 2
        assert db.get(LoginBucket, "synthetic-budget").failures == 4
        events = list(db.scalars(select(Audit)))
        assert len(events) == 2 and all(
            event.event == "operator_account_revoke"
            and event.actor == "deployment_admin"
            and event.details == {"reason": "policy_change", "revoked_sessions": 2}
            for event in events
        )
        assert revoke_all_operator_sessions(db, reason="policy_change", apply=True) == {
            "affected_accounts": 0,
            "sessions": 0,
        }
        assert db.scalar(select(func.count()).select_from(Audit)) == 2
    engine.dispose()
