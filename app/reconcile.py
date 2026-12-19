"""Reconciliation engine.

Matches store orders, gateway payments, settlements, refunds, chargebacks,
courier COD remittances and the bank statement, and lists every exception
with the money at stake and a one-line reason.

Core ideas
- Evidence before belief: a payment counts as received only when it shows up in
  a gateway settlement, and a settlement only when the bank credit matches.
  Webhooks are used to link payments to orders, never as proof of receipt.
- "Late" is not "lost": money that is still inside the normal settlement or
  remittance window is reported as in transit, not as an exception.
- Every rupee is accounted for: expected = received + in transit + exceptions.
  Any gap that no exception explains becomes an UNEXPLAINED_SHORTFALL.

Run from the command line:
    python -m app.reconcile data/2026-11
"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import models as m
from app.ingest import IST, UTC

# Business windows. They are constants on purpose so they are easy to explain and change.
SETTLEMENT_SLA_DAYS = 3  # gateways settle in 1-2 days; one extra day of grace
BANK_CREDIT_GRACE_DAYS = 2  # a settlement should reach the bank on the settlement date
COD_REMIT_DAYS = 10  # couriers agree to remit within 10 days of delivery

PAID_STATUSES = {"paid", "partially_refunded", "refunded"}

PRIORITY = {
    "PAID_BUT_PAYMENT_FAILED": "HIGH",
    "PAID_WITHOUT_PAYMENT_RECORD": "HIGH",
    "CAPTURED_BUT_ORDER_NOT_PAID": "HIGH",
    "DUPLICATE_PAYMENT": "HIGH",
    "PAYMENT_AMOUNT_MISMATCH": "MEDIUM",
    "PAYMENT_FOR_UNKNOWN_ORDER": "HIGH",
    "MISSING_SETTLEMENT": "HIGH",
    "SETTLEMENT_AMOUNT_MISMATCH": "HIGH",
    "SETTLEMENT_FEE_MISMATCH": "MEDIUM",
    "DUPLICATE_SETTLEMENT_ITEM": "HIGH",
    "UNKNOWN_SETTLEMENT_ITEM": "MEDIUM",
    "SETTLEMENT_NOT_IN_BANK": "HIGH",
    "SETTLEMENT_BANK_AMOUNT_MISMATCH": "HIGH",
    "UNMATCHED_BANK_CREDIT": "MEDIUM",
    "REFUND_FAILED": "HIGH",
    "REFUND_FAILED_BUT_DEDUCTED": "HIGH",
    "REFUND_NOT_DEDUCTED": "MEDIUM",
    "REFUND_SETTLEMENT_MISMATCH": "MEDIUM",
    "REFUND_EXCEEDS_PAYMENT": "HIGH",
    "REFUND_FOR_UNKNOWN_ORDER": "MEDIUM",
    "ORDER_REFUND_STATUS_MISMATCH": "MEDIUM",
    "CHARGEBACK_NOT_DEDUCTED": "MEDIUM",
    "CHARGEBACK_WON_BUT_DEDUCTED": "HIGH",
    "COD_REMITTANCE_OVERDUE": "HIGH",
    "COD_SHORT_REMITTANCE": "HIGH",
    "COD_COLLECTION_MISMATCH": "MEDIUM",
    "COD_DUPLICATE_REMITTANCE": "HIGH",
    "COD_REMITTANCE_UNKNOWN_ORDER": "MEDIUM",
    "COD_BATCH_NOT_IN_BANK": "HIGH",
    "COD_BATCH_BANK_AMOUNT_MISMATCH": "HIGH",
    "UNEXPLAINED_SHORTFALL": "HIGH",
}
PRIORITY_RANK = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}

# Issue types that explain money an order should have brought in but did not.
SHORTFALL_TYPES = {
    "PAID_BUT_PAYMENT_FAILED",
    "PAID_WITHOUT_PAYMENT_RECORD",
    "PAYMENT_AMOUNT_MISMATCH",
    "MISSING_SETTLEMENT",
    "COD_REMITTANCE_OVERDUE",
    "COD_SHORT_REMITTANCE",
    "COD_COLLECTION_MISMATCH",
    "UNEXPLAINED_SHORTFALL",
}


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

def as_utc(value: datetime) -> datetime:
    """Treat a naive datetime from the database as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def ist_date(value: datetime) -> date:
    """The calendar date of a moment in Indian time."""
    return as_utc(value).astimezone(IST).date()


def rs(paise: int) -> str:
    """Format paise as 'Rs 1,234.50' for explanations."""
    return f"Rs {paise / 100:,.2f}"


def rupees_text(paise: int) -> str:
    """Format paise as a plain two-decimal rupee string for CSV."""
    return str((Decimal(paise) / 100).quantize(Decimal("0.01")))


# ----------------------------------------------------------------------------
# Result types
# ----------------------------------------------------------------------------

@dataclass
class Issue:
    """One exception: what is wrong, where, how much money, and why."""

    issue_type: str
    order_id: str
    payment_id: str
    amount_paise: int
    explanation: str
    evidence: dict = field(default_factory=dict)

    @property
    def priority(self) -> str:
        return PRIORITY.get(self.issue_type, "MEDIUM")


@dataclass
class ReconResult:
    """Everything the reconciliation found for one period."""

    period: str
    as_of: date
    issues: list[Issue]
    resolved: list[dict]
    in_transit: dict
    tieout: dict
    notes: list[str]

    def counts(self) -> dict:
        """Issue count and total amount per issue type."""
        summary: dict = {}
        for issue in self.issues:
            entry = summary.setdefault(issue.issue_type, {"count": 0, "amount_paise": 0})
            entry["count"] += 1
            entry["amount_paise"] += issue.amount_paise
        return summary


@dataclass
class _Capture:
    gateway: str
    payment_id: str
    order_id: str
    amount_paise: int
    captured_at: datetime  # UTC
    source: str  # "file" or "webhook"
    fee_paise: int = 0


# ----------------------------------------------------------------------------
# The engine
# ----------------------------------------------------------------------------

class _Run:
    """One reconciliation run for one period."""

    def __init__(self, session: Session, period: str, as_of: Optional[date]) -> None:
        self.session = session
        self.period = period
        year, month = int(period[:4]), int(period[5:7])
        self.start = date(year, month, 1)
        self.end = date(year + (month == 12), month % 12 + 1, 1)
        self.issues: list[Issue] = []
        self.resolved: list[dict] = []
        self.notes: list[str] = []
        self._load()
        self.as_of = as_of or self._infer_as_of()
        self.in_transit = {
            "payments": {"count": 0, "amount_paise": 0},
            "cod": {"count": 0, "amount_paise": 0},
            "bank": {"count": 0, "amount_paise": 0},
        }

    # ---- loading -----------------------------------------------------------

    def _rows(self, model):
        return list(self.session.scalars(select(model).where(model.period == self.period)))

    def _load(self) -> None:
        self.orders = {o.order_id: o for o in self._rows(m.Order)}
        self.payments = self._rows(m.Payment)
        self.refunds = self._rows(m.Refund)
        self.chargebacks = self._rows(m.Chargeback)
        self.items = self._rows(m.SettlementItem)
        self.cod_rows = self._rows(m.CodRemittance)
        self.bank = self._rows(m.BankTxn)
        hook_states = list(self.session.scalars(select(m.WebhookPaymentState)))

        self.captures: list[_Capture] = []
        self.failed_orders: set[str] = set()
        file_keys: set = set()
        for p in self.payments:
            file_keys.add((p.gateway, p.payment_id))
            if p.status == "captured":
                self.captures.append(
                    _Capture(p.gateway, p.payment_id, p.order_id, p.amount_paise,
                             as_utc(p.created_at), "file", p.fee_paise + p.tax_paise)
                )
            elif p.status == "failed":
                self.failed_orders.add(p.order_id)
        for h in hook_states:
            if (h.gateway, h.payment_id) in file_keys or not h.order_id:
                continue
            if h.state == "captured" and h.amount_paise:
                self.captures.append(
                    _Capture(h.gateway, h.payment_id, h.order_id, h.amount_paise,
                             as_utc(h.last_event_time), "webhook")
                )
            elif h.state == "failed":
                self.failed_orders.add(h.order_id)

        self.captures_by_order: dict[str, list[_Capture]] = defaultdict(list)
        for c in sorted(self.captures, key=lambda c: c.captured_at):
            self.captures_by_order[c.order_id].append(c)

        self.payment_items: dict = defaultdict(list)
        self.refund_items: dict = defaultdict(list)
        self.adjustment_items: dict = defaultdict(list)
        for i in self.items:
            if i.kind == "payment":
                self.payment_items[(i.gateway, i.entity_id)].append(i)
            elif i.kind == "refund":
                self.refund_items[(i.gateway, i.entity_id)].append(i)
            elif i.kind == "adjustment":
                self.adjustment_items[i.entity_id].append(i)

        self.processed_refunds: dict[str, int] = defaultdict(int)
        self.refunds_by_order: dict[str, list] = defaultdict(list)
        for r in self.refunds:
            self.refunds_by_order[r.order_id].append(r)
            if r.status == "processed":
                self.processed_refunds[r.order_id] += r.amount_paise

    def _infer_as_of(self) -> date:
        """The latest date any settlement, remittance or bank file reaches."""
        dates = [b.txn_date for b in self.bank]
        dates += [i.settled_on for i in self.items]
        dates += [r.remittance_date for r in self.cod_rows]
        return max(dates) if dates else self.end - timedelta(days=1)

    # ---- helpers -----------------------------------------------------------

    def add(self, issue_type: str, order_id: str, payment_id: str, amount_paise: int,
            explanation: str, **evidence) -> None:
        if amount_paise <= 0:
            return
        self.issues.append(
            Issue(issue_type, order_id or "", payment_id or "", int(amount_paise), explanation, evidence)
        )

    def _in_window(self, moment: datetime) -> bool:
        return self.start <= ist_date(moment) < self.end

    # ---- 1. gateway captures versus settlements ----------------------------

    def check_captures(self) -> None:
        self.cap_state: dict = {}
        self.out_of_period = 0
        for cap in self.captures:
            day = ist_date(cap.captured_at)
            key = (cap.gateway, cap.payment_id)
            items = self.payment_items.get(key, [])

            if cap.order_id not in self.orders:
                if self._in_window(cap.captured_at):
                    self.add(
                        "PAYMENT_FOR_UNKNOWN_ORDER", cap.order_id, cap.payment_id, cap.amount_paise,
                        f"{cap.gateway.title()} captured {rs(cap.amount_paise)} for order {cap.order_id}, "
                        "which does not exist in the store orders.",
                        gateway=cap.gateway, settled=bool(items),
                    )
                else:
                    self.out_of_period += 1
                continue

            if items:
                self.cap_state[key] = "settled"
                gross = sum(i.amount_paise for i in items)
                if len(items) > 1:
                    self.add(
                        "DUPLICATE_SETTLEMENT_ITEM", cap.order_id, cap.payment_id, gross - cap.amount_paise,
                        f"Payment {cap.payment_id} appears {len(items)} times in {cap.gateway.title()} "
                        f"settlements, so it was paid out more than once.",
                    )
                elif gross != cap.amount_paise:
                    self.add(
                        "SETTLEMENT_AMOUNT_MISMATCH", cap.order_id, cap.payment_id, abs(gross - cap.amount_paise),
                        f"{cap.gateway.title()} captured {rs(cap.amount_paise)} but settled {rs(gross)} "
                        f"for payment {cap.payment_id}.",
                    )
                if len(items) == 1 and cap.source == "file":
                    settled_fee = items[0].fee_paise + items[0].tax_paise
                    if settled_fee != cap.fee_paise:
                        self.add(
                            "SETTLEMENT_FEE_MISMATCH", cap.order_id, cap.payment_id, abs(settled_fee - cap.fee_paise),
                            f"Fee and GST deducted at settlement ({rs(settled_fee)}) differ from the payment "
                            f"report ({rs(cap.fee_paise)}) for payment {cap.payment_id}.",
                        )
                continue

            age = (self.as_of - day).days
            if age <= SETTLEMENT_SLA_DAYS:
                self.cap_state[key] = "in_transit"
                self.in_transit["payments"]["count"] += 1
                self.in_transit["payments"]["amount_paise"] += cap.amount_paise
            else:
                self.cap_state[key] = "missing"
                self.add(
                    "MISSING_SETTLEMENT", cap.order_id, cap.payment_id, cap.amount_paise,
                    f"{cap.gateway.title()} captured {rs(cap.amount_paise)} on {day.isoformat()} but it is "
                    f"in no settlement as of {self.as_of.isoformat()}, {age} days later.",
                    age_days=age, gateway=cap.gateway,
                )

        known = {(c.gateway, c.payment_id) for c in self.captures}
        carry_over_until = self.start + timedelta(days=SETTLEMENT_SLA_DAYS)
        for key, items in self.payment_items.items():
            if key in known:
                continue
            for item in items:
                if item.settled_on < carry_over_until:
                    self.resolved.append({
                        "kind": "CARRY_OVER_SETTLEMENT", "order_id": "", "payment_id": item.entity_id,
                        "amount_paise": item.amount_paise,
                        "note": "Settled in the first days of the period; most likely captured in the previous period.",
                    })
                else:
                    self.add(
                        "UNKNOWN_SETTLEMENT_ITEM", "", item.entity_id, item.amount_paise,
                        f"{item.gateway.title()} settled payment {item.entity_id} on {item.settled_on.isoformat()} "
                        "but no captured payment for it exists.",
                        settlement_id=item.settlement_id,
                    )

    # ---- 2. orders: payment present, right amount, no duplicates -----------

    def check_orders(self) -> None:
        self.tie = {
            "prepaid": {"expected": 0, "settled": 0, "in_transit": 0, "shortfall": 0},
            "cod": {"expected": 0, "settled": 0, "in_transit": 0, "shortfall": 0},
        }
        self.shortfall_by_order: dict[str, int] = {}

        for order_id, order in self.orders.items():
            caps = self.captures_by_order.get(order_id, [])
            total = order.total_paise
            captured_sum = sum(c.amount_paise for c in caps)
            refunded = self.processed_refunds.get(order_id, 0)
            is_prepaid = order.payment_method == "prepaid"

            if is_prepaid and order.financial_status in PAID_STATUSES and total > 0:
                self._expected_prepaid(order, caps)

            if is_prepaid and order.financial_status == "pending" and caps:
                self.add(
                    "CAPTURED_BUT_ORDER_NOT_PAID", order_id, caps[0].payment_id, captured_sum,
                    f"{rs(captured_sum)} was captured for order {order_id} but the store still shows it as pending.",
                )

            if caps:
                excess = captured_sum - total
                if len(caps) > 1 and excess > 0:
                    if refunded >= excess:
                        self.resolved.append({
                            "kind": "DUPLICATE_PAYMENT_REFUNDED", "order_id": order_id,
                            "payment_id": caps[-1].payment_id, "amount_paise": excess,
                            "note": f"Customer was charged twice and {rs(refunded)} has already been refunded.",
                        })
                    else:
                        self.add(
                            "DUPLICATE_PAYMENT", order_id, caps[-1].payment_id, excess - refunded,
                            f"Customer was charged {len(caps)} times for order {order_id} "
                            f"({rs(captured_sum)} captured against a total of {rs(total)}) and the extra "
                            f"{rs(excess - refunded)} has not been refunded.",
                            payment_ids=[c.payment_id for c in caps],
                        )
                elif captured_sum != total:
                    direction = "less" if captured_sum < total else "more"
                    self.add(
                        "PAYMENT_AMOUNT_MISMATCH", order_id, caps[0].payment_id, abs(total - captured_sum),
                        f"The gateway captured {rs(captured_sum)}, which is {direction} than the "
                        f"order total of {rs(total)}.",
                    )

            if captured_sum and refunded > captured_sum:
                self.add(
                    "REFUND_EXCEEDS_PAYMENT", order_id, caps[0].payment_id, refunded - captured_sum,
                    f"Refunds of {rs(refunded)} exceed the {rs(captured_sum)} the customer paid for order {order_id}.",
                )

            self._check_refund_status(order, caps, captured_sum, refunded)

    def _expected_prepaid(self, order, caps: list) -> None:
        total = order.total_paise
        bucket = self.tie["prepaid"]
        bucket["expected"] += total
        remaining = total
        for cap in caps:
            if remaining <= 0:
                break
            take = min(cap.amount_paise, remaining)
            remaining -= take
            state = self.cap_state.get((cap.gateway, cap.payment_id), "settled")
            if state == "settled":
                bucket["settled"] += take
            elif state == "in_transit":
                bucket["in_transit"] += take
            else:
                bucket["shortfall"] += take
                self.shortfall_by_order[order.order_id] = self.shortfall_by_order.get(order.order_id, 0) + take
        if remaining > 0:
            bucket["shortfall"] += remaining
            self.shortfall_by_order[order.order_id] = self.shortfall_by_order.get(order.order_id, 0) + remaining
            if not caps:
                if order.order_id in self.failed_orders:
                    self.add(
                        "PAID_BUT_PAYMENT_FAILED", order.order_id, "", total,
                        f"Order {order.order_id} is marked paid but every payment attempt for it failed.",
                    )
                else:
                    self.add(
                        "PAID_WITHOUT_PAYMENT_RECORD", order.order_id, "", total,
                        f"Order {order.order_id} is marked paid but no gateway payment or webhook exists for it.",
                    )

    def _check_refund_status(self, order, caps: list, captured_sum: int, refunded: int) -> None:
        rows = self.refunds_by_order.get(order.order_id, [])
        status = order.financial_status
        if status in {"refunded", "partially_refunded"} and not rows:
            self.add(
                "ORDER_REFUND_STATUS_MISMATCH", order.order_id, caps[0].payment_id if caps else "", order.total_paise,
                f"The store shows order {order.order_id} as {status.replace('_', ' ')} but no refund exists.",
            )
        if status == "paid" and refunded:
            excess = max(captured_sum - order.total_paise, 0)
            leftover = refunded - min(refunded, excess)
            if leftover > 0:
                self.add(
                    "ORDER_REFUND_STATUS_MISMATCH", order.order_id, caps[0].payment_id if caps else "", leftover,
                    f"{rs(leftover)} was refunded on order {order.order_id} but the store still shows it as paid.",
                )

    # ---- 3. refunds and chargebacks ----------------------------------------

    def check_refunds(self) -> None:
        for refund in self.refunds:
            key = (refund.gateway, refund.refund_id)
            items = self.refund_items.get(key, [])
            order = self.orders.get(refund.order_id)

            if order is None:
                self.add(
                    "REFUND_FOR_UNKNOWN_ORDER", refund.order_id, refund.payment_id, refund.amount_paise,
                    f"Refund {refund.refund_id} was issued for order {refund.order_id}, which is not in the store.",
                )

            if refund.status == "failed":
                shown = f" The store shows the order as {order.financial_status.replace('_', ' ')}." if order else ""
                self.add(
                    "REFUND_FAILED", refund.order_id, refund.payment_id, refund.amount_paise,
                    f"Refund {refund.refund_id} of {rs(refund.amount_paise)} failed, so the customer has not been paid.{shown}",
                    refund_id=refund.refund_id,
                )
                if items:
                    self.add(
                        "REFUND_FAILED_BUT_DEDUCTED", refund.order_id, refund.payment_id, refund.amount_paise,
                        f"Failed refund {refund.refund_id} was still deducted from a {refund.gateway.title()} settlement.",
                    )
                continue

            if not items:
                age = (self.as_of - ist_date(refund.created_at)).days
                if age > SETTLEMENT_SLA_DAYS:
                    self.add(
                        "REFUND_NOT_DEDUCTED", refund.order_id, refund.payment_id, refund.amount_paise,
                        f"Refund {refund.refund_id} of {rs(refund.amount_paise)} was processed {age} days ago "
                        "but no settlement deducts it.",
                        refund_id=refund.refund_id,
                    )
            else:
                deducted = abs(sum(i.amount_paise for i in items))
                if deducted != refund.amount_paise:
                    self.add(
                        "REFUND_SETTLEMENT_MISMATCH", refund.order_id, refund.payment_id,
                        abs(deducted - refund.amount_paise),
                        f"Refund {refund.refund_id} is {rs(refund.amount_paise)} but the settlement deducted {rs(deducted)}.",
                    )

    def check_chargebacks(self) -> None:
        payment_order = {(c.gateway, c.payment_id): c.order_id for c in self.captures}
        for cb in self.chargebacks:
            deducted = cb.dispute_id in self.adjustment_items
            order_id = payment_order.get((cb.gateway, cb.payment_id), "")
            if cb.status in {"open", "lost"} and not deducted:
                later = " The dispute was opened after the latest settlement in the files, so the deduction is still to come." \
                    if cb.opened_at > self.as_of else ""
                self.add(
                    "CHARGEBACK_NOT_DEDUCTED", order_id, cb.payment_id, cb.amount_paise,
                    f"Dispute {cb.dispute_id} ({cb.status}, {cb.reason}) for {rs(cb.amount_paise)} "
                    f"has not been deducted from any settlement.{later}",
                    dispute_id=cb.dispute_id,
                )
            elif cb.status == "won" and deducted:
                self.add(
                    "CHARGEBACK_WON_BUT_DEDUCTED", order_id, cb.payment_id, cb.amount_paise,
                    f"Dispute {cb.dispute_id} was won but {rs(cb.amount_paise)} was still deducted from a settlement.",
                    dispute_id=cb.dispute_id,
                )

    # ---- 4. settlements versus the bank ------------------------------------

    def check_bank(self) -> None:
        neft: dict[str, int] = defaultdict(int)
        imps: dict[str, int] = defaultdict(int)
        for b in self.bank:
            if b.credit_paise and b.ref_kind == "NEFT" and b.ref:
                neft[b.ref] += b.credit_paise
            elif b.credit_paise and b.ref_kind == "IMPS" and b.ref:
                imps[b.ref] += b.credit_paise

        batches: dict[str, dict] = {}
        for i in self.items:
            batch = batches.setdefault(i.utr, {"net": 0, "date": i.settled_on, "id": i.settlement_id, "gateway": i.gateway})
            batch["net"] += i.amount_paise - i.fee_paise - i.tax_paise
            batch["date"] = max(batch["date"], i.settled_on)

        self.bridge = {"settled_net": 0, "credited": 0, "in_transit": 0, "exceptions": 0}
        for utr, batch in batches.items():
            if batch["net"] <= 0:
                continue
            self.bridge["settled_net"] += batch["net"]
            credited = neft.get(utr)
            if credited is None:
                age = (self.as_of - batch["date"]).days
                if age <= BANK_CREDIT_GRACE_DAYS:
                    self.in_transit["bank"]["count"] += 1
                    self.in_transit["bank"]["amount_paise"] += batch["net"]
                    self.bridge["in_transit"] += batch["net"]
                else:
                    self.bridge["exceptions"] += batch["net"]
                    self.add(
                        "SETTLEMENT_NOT_IN_BANK", "", batch["id"], batch["net"],
                        f"{batch['gateway'].title()} settled {rs(batch['net'])} on {batch['date'].isoformat()} "
                        f"(transfer {utr}) but no matching credit is in the bank statement.",
                        utr=utr,
                    )
            else:
                self.bridge["credited"] += credited
                if credited != batch["net"]:
                    self.bridge["exceptions"] += batch["net"] - credited
                    word = "less" if credited < batch["net"] else "more"
                    self.add(
                        "SETTLEMENT_BANK_AMOUNT_MISMATCH", "", batch["id"], abs(batch["net"] - credited),
                        f"The bank received {rs(credited)}, which is {word} than the {rs(batch['net'])} "
                        f"{batch['gateway'].title()} settled in transfer {utr}.",
                        utr=utr,
                    )
        for ref, credit in neft.items():
            if ref not in batches:
                self.add(
                    "UNMATCHED_BANK_CREDIT", "", ref, credit,
                    f"The bank received {rs(credit)} under reference {ref} that matches no gateway settlement.",
                )

        cod_batches: dict[str, dict] = {}
        for r in self.cod_rows:
            batch = cod_batches.setdefault(r.remittance_ref, {"sum": 0, "date": r.remittance_date, "courier": r.courier})
            batch["sum"] += r.remitted_paise
        for ref, batch in cod_batches.items():
            credited = imps.get(ref)
            if credited is None:
                age = (self.as_of - batch["date"]).days
                if age <= BANK_CREDIT_GRACE_DAYS:
                    self.in_transit["bank"]["count"] += 1
                    self.in_transit["bank"]["amount_paise"] += batch["sum"]
                else:
                    self.add(
                        "COD_BATCH_NOT_IN_BANK", "", ref, batch["sum"],
                        f"{batch['courier']} reported remitting {rs(batch['sum'])} on {batch['date'].isoformat()} "
                        f"(batch {ref}) but no matching credit is in the bank statement.",
                    )
            elif credited != batch["sum"]:
                word = "less" if credited < batch["sum"] else "more"
                self.add(
                    "COD_BATCH_BANK_AMOUNT_MISMATCH", "", ref, abs(batch["sum"] - credited),
                    f"The bank received {rs(credited)}, which is {word} than the {rs(batch['sum'])} "
                    f"{batch['courier']} reported in batch {ref}.",
                )
        for ref, credit in imps.items():
            if ref not in cod_batches:
                self.add(
                    "UNMATCHED_BANK_CREDIT", "", ref, credit,
                    f"The bank received {rs(credit)} under reference {ref} that matches no courier remittance.",
                )

    # ---- 5. cash on delivery -----------------------------------------------

    def check_cod(self) -> None:
        rows_by_order: dict[str, list] = defaultdict(list)
        for r in self.cod_rows:
            rows_by_order[r.order_id].append(r)

        bucket = self.tie["cod"]
        expected_ids = set()
        for order_id, order in self.orders.items():
            if order.payment_method != "cod" or order.total_paise <= 0:
                continue
            if order.delivery_status != "delivered" or order.delivered_at is None:
                continue
            expected_ids.add(order_id)
            total = order.total_paise
            rows = rows_by_order.get(order_id, [])
            bucket["expected"] += total

            if not rows:
                age = (self.as_of - ist_date(order.delivered_at)).days
                if age > COD_REMIT_DAYS:
                    bucket["shortfall"] += total
                    self.shortfall_by_order[order_id] = self.shortfall_by_order.get(order_id, 0) + total
                    self.add(
                        "COD_REMITTANCE_OVERDUE", order_id, "", total,
                        f"Order {order_id} was delivered {age} days ago and the courier has not remitted the "
                        f"{rs(total)} cash on delivery (limit is {COD_REMIT_DAYS} days).",
                        age_days=age,
                    )
                else:
                    bucket["in_transit"] += total
                    self.in_transit["cod"]["count"] += 1
                    self.in_transit["cod"]["amount_paise"] += total
                continue

            remitted = sum(r.remitted_paise for r in rows)
            collected = sum(r.collected_paise for r in rows)
            awb = rows[0].awb
            received = min(remitted, total)
            bucket["settled"] += received
            gap = total - received
            if gap > 0:
                bucket["shortfall"] += gap
                self.shortfall_by_order[order_id] = self.shortfall_by_order.get(order_id, 0) + gap
            if len(rows) > 1 and remitted > total:
                self.add(
                    "COD_DUPLICATE_REMITTANCE", order_id, awb, remitted - total,
                    f"The courier remitted {rs(remitted)} for order {order_id} against a total of {rs(total)}.",
                )
            if collected != total:
                self.add(
                    "COD_COLLECTION_MISMATCH", order_id, awb, abs(total - collected),
                    f"The courier collected {rs(collected)} in cash but the order total is {rs(total)}.",
                )
            if remitted < collected:
                self.add(
                    "COD_SHORT_REMITTANCE", order_id, awb, collected - remitted,
                    f"The courier collected {rs(collected)} for order {order_id} but remitted only {rs(remitted)}.",
                )

        for order_id, rows in rows_by_order.items():
            if order_id not in expected_ids:
                amount = sum(r.remitted_paise for r in rows)
                self.add(
                    "COD_REMITTANCE_UNKNOWN_ORDER", order_id, rows[0].awb, amount,
                    f"The courier remitted {rs(amount)} for order {order_id}, which is not a delivered COD order.",
                )

    # ---- 6. totals ----------------------------------------------------------

    def tie_out(self) -> dict:
        covered = {i.order_id for i in self.issues if i.issue_type in SHORTFALL_TYPES and i.order_id}
        unexplained = 0
        for order_id, gap in self.shortfall_by_order.items():
            if order_id not in covered:
                unexplained += gap
                self.add(
                    "UNEXPLAINED_SHORTFALL", order_id, "", gap,
                    f"{rs(gap)} expected for order {order_id} has not arrived and no other rule explains why.",
                )

        out = {}
        total = {"expected": 0, "settled": 0, "in_transit": 0, "shortfall": 0}
        for channel, bucket in self.tie.items():
            out[channel] = dict(bucket)
            for key in total:
                total[key] += bucket[key]
        out["total"] = total
        out["unexplained_paise"] = unexplained
        out["balanced"] = (
            total["expected"] == total["settled"] + total["in_transit"] + total["shortfall"]
        )
        bridge = dict(self.bridge)
        bridge["balanced"] = (
            bridge["settled_net"] == bridge["credited"] + bridge["in_transit"] + bridge["exceptions"]
        )
        gross = sum(i.amount_paise for i in self.items if i.kind == "payment")
        bridge["gross_payments"] = gross
        bridge["fees_and_gst"] = sum(i.fee_paise + i.tax_paise for i in self.items)
        bridge["refunds_deducted"] = -sum(i.amount_paise for i in self.items if i.kind == "refund")
        bridge["chargebacks_deducted"] = -sum(i.amount_paise for i in self.items if i.kind == "adjustment")
        out["cash_bridge"] = bridge
        return out


def reconcile(session: Session, period: str, as_of: Optional[date] = None) -> ReconResult:
    """Run every check for one period and return the exceptions and totals."""
    run = _Run(session, period, as_of)
    run.check_captures()
    run.check_orders()
    run.check_refunds()
    run.check_chargebacks()
    run.check_bank()
    run.check_cod()
    tieout = run.tie_out()

    webhook_linked = sum(1 for c in run.captures if c.source == "webhook" and c.order_id in run.orders)
    if webhook_linked:
        run.notes.append(
            f"{webhook_linked} payments missing from the gateway export were linked to their orders "
            "through webhooks (the export is cut at midnight UTC, not IST)."
        )
    if run.out_of_period:
        run.notes.append(
            f"{run.out_of_period} captured payments for orders outside this period were ignored "
            "(they belong to the next month)."
        )
    run.issues.sort(key=lambda i: (PRIORITY_RANK[i.priority], -i.amount_paise, i.issue_type, i.order_id, i.payment_id))
    return ReconResult(
        period=period, as_of=run.as_of, issues=run.issues, resolved=run.resolved,
        in_transit=run.in_transit, tieout=tieout, notes=run.notes,
    )


# ----------------------------------------------------------------------------
# Saving and exporting
# ----------------------------------------------------------------------------

def save_issues(session: Session, result: ReconResult) -> int:
    """Replace the stored exceptions of a period with the latest result."""
    import json

    session.execute(delete(m.ExceptionRecord).where(m.ExceptionRecord.period == result.period))
    seen: set = set()
    saved = 0
    for issue in result.issues:
        key = (issue.issue_type, issue.order_id, issue.payment_id)
        if key in seen:
            continue
        seen.add(key)
        session.add(
            m.ExceptionRecord(
                period=result.period, issue_type=issue.issue_type, priority=issue.priority,
                order_id=issue.order_id, payment_id=issue.payment_id, amount_paise=issue.amount_paise,
                explanation=issue.explanation, evidence=json.dumps(issue.evidence, default=str),
            )
        )
        saved += 1
    session.commit()
    return saved


CSV_COLUMNS = ["issue_type", "order_id", "payment_id", "amount", "explanation"]


def write_exceptions_csv(issues: list[Issue], path: Path) -> Path:
    """Write exceptions.csv with exactly the columns the brief asks for."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        for issue in issues:
            writer.writerow([
                issue.issue_type, issue.order_id, issue.payment_id,
                rupees_text(issue.amount_paise), issue.explanation,
            ])
    return path


def format_summary(result: ReconResult) -> str:
    """Plain text summary for the command line."""
    lines = [f"Period {result.period}, data reaches {result.as_of.isoformat()}", ""]
    lines.append(f"{'issue type':34} {'count':>5} {'amount (Rs)':>14}")
    lines.append("-" * 55)
    for issue_type, entry in sorted(result.counts().items(), key=lambda kv: -kv[1]["amount_paise"]):
        lines.append(f"{issue_type:34} {entry['count']:>5} {entry['amount_paise'] / 100:>14,.2f}")
    lines.append("-" * 55)
    lines.append(f"{'total exceptions':34} {len(result.issues):>5}")
    lines.append("")
    lines.append("Tie-out (Rs): expected = settled + in transit + exceptions")
    for channel in ("prepaid", "cod", "total"):
        t = result.tieout[channel]
        lines.append(
            f"  {channel:8} expected {t['expected'] / 100:>14,.2f} = settled {t['settled'] / 100:>14,.2f} "
            f"+ in transit {t['in_transit'] / 100:>12,.2f} + exceptions {t['shortfall'] / 100:>12,.2f}"
        )
    lines.append(f"  balanced: {result.tieout['balanced']}   unexplained: Rs {result.tieout['unexplained_paise'] / 100:,.2f}")
    b = result.tieout["cash_bridge"]
    lines.append("")
    lines.append("Cash bridge (Rs): gateway payouts versus bank")
    lines.append(
        f"  gross {b['gross_payments'] / 100:,.2f} - fees and GST {b['fees_and_gst'] / 100:,.2f} "
        f"- refunds {b['refunds_deducted'] / 100:,.2f} - chargebacks {b['chargebacks_deducted'] / 100:,.2f} "
        f"= net settled {b['settled_net'] / 100:,.2f}"
    )
    lines.append(
        f"  net settled = bank credits {b['credited'] / 100:,.2f} + in transit {b['in_transit'] / 100:,.2f} "
        f"+ exceptions {b['exceptions'] / 100:,.2f}   balanced: {b['balanced']}"
    )
    if result.resolved:
        lines.append("")
        lines.append(f"Resolved (looked wrong, already explained): {len(result.resolved)}")
        for entry in result.resolved:
            lines.append(f"  {entry['kind']} {entry['order_id']} {rs(entry['amount_paise'])}")
    for note in result.notes:
        lines.append(f"Note: {note}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Command line entry point: python -m app.reconcile <folder> [period]"""
    from app.db import SessionLocal, init_db
    from app.ingest import format_results, load_folder
    from app.webhook_state import load_feed

    if len(argv) < 2:
        print("Usage: python -m app.reconcile <folder> [period]")
        return 2
    folder = Path(argv[1])
    period = argv[2] if len(argv) > 2 else folder.name

    init_db()
    with SessionLocal() as session:
        print(format_results(load_folder(session, folder, period)))
        feed = folder / "webhook_events.jsonl"
        if feed.exists():
            fed = load_feed(session, feed)
            print(f"\nWebhook feed: read {fed.read}, applied {fed.applied}, stale {fed.stale}, rejected {fed.rejected}")
        result = reconcile(session, period)
        save_issues(session, result)
        path = write_exceptions_csv(result.issues, Path("output") / "exceptions.csv")
        print("\n" + format_summary(result))
        print(f"\nWrote {len(result.issues)} exceptions to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
