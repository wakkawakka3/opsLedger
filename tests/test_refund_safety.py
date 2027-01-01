from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.database.connection import build_engine
from app.database.models import Order, Refund
from app.services.refund_service import issue_approval_token
from app.tools.refund_eligibility import RefundEligibilityInput, evaluate_refund_eligibility
from app.tools.refund_executor import RefundExecutorInput, execute_refund_tool


def test_rejects_missing_or_invalid_approval_token(db_session):
    res = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-1001",
            idempotency_key="idem-invalid-tok-1",
            approval_token="APR-DOESNOTEXIST",
        ),
    )
    assert res.ok is False
    assert res.outcome == "invalid_approval"
    assert db_session.query(Refund).filter(Refund.order_id == "ORD-1001").count() == 0


def test_stale_approval_cannot_execute_changed_refund_calculation(db_session):
    eligibility = evaluate_refund_eligibility(
        db_session, RefundEligibilityInput(order_id="ORD-1002")
    )
    token = issue_approval_token(db_session, eligibility)

    order = db_session.get(Order, "ORD-1002")
    order.item_subtotal += Decimal("1.00")
    db_session.commit()

    result = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-1002",
            idempotency_key="stale-approval-1002",
            approval_token=token.token,
        ),
    )

    assert result.ok is False
    assert result.outcome == "stale_approval"
    assert db_session.query(Refund).filter(Refund.order_id == "ORD-1002").count() == 0
    assert token.used_at is not None


def test_idempotent_replay_and_different_key_duplicate_block(db_session):
    elig = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1001"))
    tok1 = issue_approval_token(db_session, elig)

    first = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-1001",
            idempotency_key="idem-order-1001-a",
            approval_token=tok1.token,
        ),
    )
    assert first.ok is True
    assert first.outcome == "succeeded"

    # Exact replay with same idempotency key returns original record, never charges twice
    replay = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-1001",
            idempotency_key="idem-order-1001-a",
            approval_token=tok1.token,
        ),
    )
    assert replay.ok is True
    assert replay.outcome == "idempotent_replay"
    assert replay.idempotent_replay is True
    assert replay.refund["refund_id"] == first.refund["refund_id"]

    # Attempting a brand-new idempotency key on the already refunded order is blocked
    second_attempt = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-1001",
            idempotency_key="idem-order-1001-b",
            approval_token=tok1.token,
        ),
    )
    assert second_attempt.ok is False
    assert second_attempt.outcome == "duplicate_blocked"
    assert db_session.query(Refund).filter(Refund.order_id == "ORD-1001").count() == 1


def test_concurrent_requests_never_issue_two_refunds(temp_db_engine):
    _engine, session_factory = temp_db_engine
    with session_factory() as db:
        elig = evaluate_refund_eligibility(db, RefundEligibilityInput(order_id="ORD-1002"))
        tok = issue_approval_token(db, elig)
        token_str = tok.token

    def _worker(idx: int):
        with session_factory() as s:
            return execute_refund_tool(
                s,
                RefundExecutorInput(
                    order_id="ORD-1002",
                    idempotency_key=f"idem-concurrent-{idx}",
                    approval_token=token_str,
                ),
            )

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(_worker, range(5)))

    succeeded = [o for o in outcomes if o.ok is True and o.outcome == "succeeded"]
    assert len(succeeded) == 1
    with session_factory() as db:
        assert db.query(Refund).filter(Refund.order_id == "ORD-1002", Refund.status == "succeeded").count() == 1


def test_db_partial_unique_index_blocks_raw_duplicate_insert(db_session):
    db_session.add(
        Refund(
            id="REF-RAW-1",
            order_id="ORD-1003",
            idempotency_key="raw-key-1",
            requested_amount=Decimal("260.00"),
            approved_amount=Decimal("260.00"),
            status="succeeded",
        )
    )
    db_session.commit()

    db_session.add(
        Refund(
            id="REF-RAW-2",
            order_id="ORD-1003",
            idempotency_key="raw-key-2",
            requested_amount=Decimal("260.00"),
            approved_amount=Decimal("260.00"),
            status="succeeded",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_refund_persists_across_simulated_server_restart(tmp_path):
    db_url = f"sqlite:///{(tmp_path / 'restart.db').as_posix()}"
    from app.database.connection import init_db
    from app.database.seed import seed_database

    eng1 = build_engine(db_url)
    init_db(eng1)
    SF1 = sessionmaker(bind=eng1, autoflush=False, autocommit=False, expire_on_commit=False)
    with SF1() as db:
        seed_database(db)
        elig = evaluate_refund_eligibility(db, RefundEligibilityInput(order_id="ORD-1004"))
        tok = issue_approval_token(db, elig)
        out = execute_refund_tool(
            db,
            RefundExecutorInput(order_id="ORD-1004", idempotency_key="persist-key-1004", approval_token=tok.token),
        )
        assert out.ok is True
        tok_str = tok.token
    eng1.dispose()

    # Re-open a brand new engine & session factory simulating a process restart
    eng2 = build_engine(db_url)
    SF2 = sessionmaker(bind=eng2, autoflush=False, autocommit=False, expire_on_commit=False)
    with SF2() as db:
        retry = execute_refund_tool(
            db,
            RefundExecutorInput(order_id="ORD-1004", idempotency_key="persist-key-1004", approval_token=tok_str),
        )
        assert retry.idempotent_replay is True
        assert db.query(Refund).filter(Refund.order_id == "ORD-1004").count() == 1
    eng2.dispose()
