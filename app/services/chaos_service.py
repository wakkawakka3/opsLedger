from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, TypeVar

from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import AppState, Order


logger = logging.getLogger(__name__)
T = TypeVar("T")


class TransientGatewayError(RuntimeError):
    """Temporary HTTP 503 error from the simulated payment processor."""

    status_code = 503


class GatewayTimeoutError(TimeoutError):
    """Persistent HTTP 504 timeout from the simulated payment processor."""

    status_code = 504


@dataclass
class RetryOutcome:
    succeeded: bool
    attempts: int
    result: object | None = None
    last_error: Exception | None = None
    attempt_log: list[dict] = field(default_factory=list)


def get_chaos_mode(db: Session) -> bool:
    row = db.get(AppState, "chaos_mode")
    if row is None:
        return settings.chaos_mode_default
    return row.value.lower() == "true"


def set_chaos_mode(db: Session, enabled: bool) -> bool:
    row = db.get(AppState, "chaos_mode")
    value = "true" if enabled else "false"
    if row is None:
        db.add(AppState(key="chaos_mode", value=value))
    else:
        row.value = value
    db.commit()
    logger.info("Chaos Mode set to %s", value)
    return enabled


def execute_with_retry(
    operation: Callable[[int], T],
    max_retries: int | None = None,
    base_backoff_seconds: float | None = None,
) -> RetryOutcome:
    """Run an operation with bounded retries and exponential backoff."""
    retries = settings.chaos_max_retries if max_retries is None else max_retries
    retries = max(1, min(retries, 5))
    base_delay = (
        settings.chaos_base_backoff_seconds
        if base_backoff_seconds is None
        else base_backoff_seconds
    )

    attempt_log: list[dict] = []
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            result = operation(attempt)
            attempt_log.append({"attempt": attempt, "status": "ok", "error": None})
            return RetryOutcome(
                succeeded=True,
                attempts=attempt,
                result=result,
                attempt_log=attempt_log,
            )
        except (TransientGatewayError, GatewayTimeoutError) as exc:
            last_error = exc
            delay = round(base_delay * (2 ** (attempt - 1)), 3) if attempt < retries else 0.0
            attempt_log.append(
                {
                    "attempt": attempt,
                    "status": "error",
                    "http_status": exc.status_code,
                    "error": str(exc),
                    "backoff_seconds": delay,
                }
            )
            logger.warning(
                "Payment gateway attempt %s/%s failed (%s). Backoff: %ss",
                attempt,
                retries,
                exc,
                delay,
            )
            if attempt < retries and delay > 0:
                time.sleep(delay)

    return RetryOutcome(
        succeeded=False,
        attempts=retries,
        last_error=last_error,
        attempt_log=attempt_log,
    )


def simulate_payment_refund(
    order: Order,
    amount_str: str,
    chaos_enabled: bool,
    attempt: int,
) -> dict:
    """Simulated payment gateway honoring Chaos Mode fault injection on fixed test orders."""
    if chaos_enabled and order.chaos_scenario == "transient_503":
        if attempt <= 2:
            raise TransientGatewayError(
                f"HTTP 503 Service Unavailable for {order.id} (attempt {attempt})."
            )
    elif chaos_enabled and order.chaos_scenario == "cancel_then_timeout":
        raise GatewayTimeoutError(
            f"HTTP 504 Gateway Timeout while refunding {order.id} after shipment cancellation (attempt {attempt})."
        )

    return {
        "gateway_ref": f"GW-{order.id}-{attempt}",
        "amount": amount_str,
        "payment_method": order.payment_method,
        "status": "settled",
    }
