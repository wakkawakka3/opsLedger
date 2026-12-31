---
doc_id: POL-10
title: Refund Processing, Payment Rules and 2026 Addendum
version: 3.0
effective_date: 2026-06-01
priority: 50
tags: processing, payment, method, card, upi, idempotency, timeout, partial, addendum, rounding, duplicate
---

## SEC-10.1: Payment Method and Settlement Timing
Refunds must be returned to the original payment method whenever technically possible. Estimated settlement windows after execution are 5 to 7 business days for credit or debit cards, 2 to 4 business days for UPI or instant bank transfer, and immediate for store credit.

## SEC-10.2: Human Approval and Duplicate Prevention
Every data-changing refund or cancellation requires explicit human approval confirmation and a unique `idempotency_key`. Issuing more than one successful or pending refund against the same order is strictly prohibited and enforced by database constraints.

## SEC-10.3: Partial Failures and Timeout Handling
When a multi-step cancellation succeeds at the shipment/carrier stage but the payment refund gateway fails or times out after bounded retries, the order must be placed into `cancelled_refund_pending` status with the refund logged as `timeout_pending_reconciliation`. The incident must be escalated to Finance Operations immediately and never reported as completed.

## SEC-10.4: Deterministic Currency Rounding
All monetary calculations are computed strictly in backend Python using `Decimal` arithmetic with `ROUND_HALF_UP` to two decimal places (`0.01`). Large language models may never calculate or modify final refund amounts.

## SEC-10.5: Dated Addendum — Opened Electronics Fee and Window Update
effective_date: 2026-06-01
priority: 50
supersedes: 01_refund_policy.md#SEC-1.2, 01_refund_policy.md#SEC-1.5, 06_return_eligibility.md#SEC-6.3
Effective for orders placed on or after June 1, 2026:
1. The discretionary opened-electronics restocking fee for Standard and Silver accounts is reduced from 15% to 10% of the item subtotal.
2. The Standard-tier opened-electronics return window is extended from 14 calendar days to 21 calendar days from delivery.
3. This addendum does NOT reduce existing Gold (5% fee, 45-day window) or Platinum (0% fee, 60-day window) tier benefits.
4. Regional statutory exceptions (09_regional_exceptions.md) and damaged/defective fee waivers (05_damaged_defective.md) continue to take higher precedence.
