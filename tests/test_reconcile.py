"""Tests for the reconciliation engine.

Small hand-built scenarios check one rule at a time. One integration test runs
the real November data pack and checks every exception type.
"""

import csv
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import models as m
from app.db import Base
from app.ingest import load_folder
from app.reconcile import CSV_COLUMNS, reconcile, save_issues, write_exceptions_csv
from app.webhook_state import load_feed

P = "2026-11"
AS_OF = date(2026, 11, 30)
DATA_FOLDER = Path(__file__).resolve().parents[1] / "data" / "2026-11"


def utc(month, day, hour=6, minute=30):
    """A UTC moment; 06:30 UTC is midday in India."""
    return datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def add_order(s, order_id, total, method="prepaid", status="paid", delivered=None, gateway="razorpay"):
    s.add(m.Order(
        period=P, order_id=order_id, created_at=utc(11, 3), customer_email=None,
        subtotal_paise=total, discount_paise=0, shipping_paise=0, total_paise=total,
        payment_method=method, gateway=gateway, financial_status=status, fulfillment_status=None,
        delivery_status="delivered" if delivered else None, delivered_at=delivered, tags=None,
    ))


def add_payment(s, payment_id, order_id, amount, status="captured", day=5, gateway="razorpay", fee=0, tax=0):
    s.add(m.Payment(
        period=P, gateway=gateway, payment_id=payment_id, order_id=order_id, amount_paise=amount,
        status=status, method="upi", fee_paise=fee, tax_paise=tax, created_at=utc(11, day),
    ))


def add_item(s, entity_id, amount, day, kind="payment", utr="UTR1", settlement_id="setl_1",
             gateway="razorpay", fee=0, tax=0):
    s.add(m.SettlementItem(
        period=P, gateway=gateway, settlement_id=settlement_id, kind=kind, entity_id=entity_id,
        amount_paise=amount, fee_paise=fee, tax_paise=tax, settled_on=date(2026, 11, day), utr=utr,
    ))


def add_bank(s, ref, credit, day, kind="NEFT"):
    s.add(m.BankTxn(
        period=P, txn_date=date(2026, 11, day), narration=f"{kind}/{ref}/X", credit_paise=credit,
        debit_paise=0, balance_paise=None, ref_kind=kind, ref=ref,
    ))


def add_refund(s, refund_id, order_id, payment_id, amount, status="processed", day=8):
    s.add(m.Refund(
        period=P, refund_id=refund_id, gateway="razorpay", order_id=order_id, payment_id=payment_id,
        amount_paise=amount, status=status, created_at=utc(11, day),
    ))


def add_cod(s, order_id, collected, remitted, ref="REF1", awb="AWB1", day=17):
    s.add(m.CodRemittance(
        period=P, courier="Courier", awb=awb, order_id=order_id, collected_paise=collected,
        remitted_paise=remitted, remittance_ref=ref, remittance_date=date(2026, 11, day),
    ))


def run(session, as_of=AS_OF):
    session.commit()
    return reconcile(session, P, as_of)


def types(result):
    return Counter(i.issue_type for i in result.issues)


def of_type(result, issue_type):
    return [i for i in result.issues if i.issue_type == issue_type]


def settled_clean_order(s, order_id="O1", payment_id="pay_1", total=100000):
    """An order that was paid, settled and credited to the bank, with fees."""
    add_order(s, order_id, total)
    add_payment(s, payment_id, order_id, total, fee=2000, tax=360)
    add_item(s, payment_id, total, 7, fee=2000, tax=360, utr="UTR1")
    add_bank(s, "UTR1", total - 2360, 7)


# ---------------------------------------------------------------------------
# Order and payment rules
# ---------------------------------------------------------------------------

def test_clean_order_has_no_exceptions_and_ties_out(session):
    settled_clean_order(session)
    result = run(session)
    assert result.issues == []
    assert result.tieout["total"]["expected"] == 100000
    assert result.tieout["total"]["settled"] == 100000
    assert result.tieout["unexplained_paise"] == 0
    assert result.tieout["balanced"] and result.tieout["cash_bridge"]["balanced"]


def test_paid_order_whose_only_attempt_failed(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_f", "O1", 50000, status="failed")
    result = run(session)
    assert types(result) == {"PAID_BUT_PAYMENT_FAILED": 1}
    assert result.issues[0].amount_paise == 50000
    assert result.tieout["total"]["shortfall"] == 50000


def test_paid_order_with_no_payment_at_all(session):
    add_order(session, "O1", 50000)
    assert types(run(session)) == {"PAID_WITHOUT_PAYMENT_RECORD": 1}


def test_webhook_links_a_payment_missing_from_the_export(session):
    add_order(session, "O1", 50000)
    session.add(m.WebhookPaymentState(
        gateway="razorpay", payment_id="pay_w", order_id="O1", state="captured",
        amount_paise=50000, last_event_time=utc(11, 1, 1, 0),
    ))
    add_item(session, "pay_w", 50000, 3, utr="UTR1")
    add_bank(session, "UTR1", 50000, 3)
    result = run(session)
    assert result.issues == []
    assert any("linked to their orders through webhooks" in note for note in result.notes)


def test_unrefunded_duplicate_charge_is_flagged_once(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000, day=5)
    add_payment(session, "pay_2", "O1", 50000, day=5)
    add_item(session, "pay_1", 50000, 7)
    add_item(session, "pay_2", 50000, 7)
    add_bank(session, "UTR1", 100000, 7)
    result = run(session)
    assert types(result) == {"DUPLICATE_PAYMENT": 1}
    assert result.issues[0].amount_paise == 50000
    assert result.tieout["total"]["expected"] == 50000
    assert result.tieout["total"]["settled"] == 50000


def test_refunded_duplicate_is_resolved_not_flagged(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000, day=5)
    add_payment(session, "pay_2", "O1", 50000, day=5)
    add_item(session, "pay_1", 50000, 7)
    add_item(session, "pay_2", 50000, 7)
    add_bank(session, "UTR1", 100000, 7)
    add_refund(session, "rfnd_1", "O1", "pay_2", 50000)
    add_item(session, "rfnd_1", -50000, 9, kind="refund", utr="UTR2", settlement_id="setl_2")
    result = run(session)
    assert result.issues == []
    assert [r["kind"] for r in result.resolved] == ["DUPLICATE_PAYMENT_REFUNDED"]


def test_customer_paid_less_than_the_order_total(session):
    add_order(session, "O1", 100000)
    add_payment(session, "pay_1", "O1", 80000)
    add_item(session, "pay_1", 80000, 7)
    add_bank(session, "UTR1", 80000, 7)
    result = run(session)
    assert types(result) == {"PAYMENT_AMOUNT_MISMATCH": 1}
    assert result.issues[0].amount_paise == 20000
    assert result.tieout["total"]["shortfall"] == 20000
    assert result.tieout["unexplained_paise"] == 0


def test_payment_for_unknown_order_only_counts_inside_the_period(session):
    add_payment(session, "pay_in", "GHOST1", 30000, day=5)
    session.add(m.Payment(
        period=P, gateway="razorpay", payment_id="pay_next", order_id="NEXT1", amount_paise=40000,
        status="captured", method="upi", fee_paise=0, tax_paise=0,
        created_at=datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc),  # 1 Dec, 01:30 in India
    ))
    result = run(session)
    assert [i.order_id for i in of_type(result, "PAYMENT_FOR_UNKNOWN_ORDER")] == ["GHOST1"]
    assert any("1 captured payments for orders outside this period" in note for note in result.notes)


# ---------------------------------------------------------------------------
# Settlement and bank rules
# ---------------------------------------------------------------------------

def test_unsettled_payment_is_in_transit_until_the_window_passes(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000, day=29)
    result = run(session)
    assert result.issues == []
    assert result.in_transit["payments"] == {"count": 1, "amount_paise": 50000}
    assert result.tieout["total"]["in_transit"] == 50000


def test_unsettled_payment_past_the_window_is_missing(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000, day=10)
    result = run(session)
    assert types(result) == {"MISSING_SETTLEMENT": 1}
    assert result.tieout["total"]["shortfall"] == 50000
    assert result.tieout["unexplained_paise"] == 0


def test_settled_amount_and_fee_must_match_the_payment(session):
    add_order(session, "O1", 100000)
    add_payment(session, "pay_1", "O1", 100000, fee=2000, tax=360)
    add_item(session, "pay_1", 99000, 7, fee=3000, tax=360)
    add_bank(session, "UTR1", 99000 - 3360, 7)
    result = run(session)
    assert types(result) == {"SETTLEMENT_AMOUNT_MISMATCH": 1, "SETTLEMENT_FEE_MISMATCH": 1}


def test_settlement_missing_from_the_bank(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000)
    add_item(session, "pay_1", 50000, 7)
    result = run(session)
    assert types(result) == {"SETTLEMENT_NOT_IN_BANK": 1}
    assert result.issues[0].amount_paise == 50000
    assert result.tieout["cash_bridge"]["exceptions"] == 50000


def test_recent_settlement_not_yet_in_bank_is_in_transit(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000, day=27)
    add_item(session, "pay_1", 50000, 29)
    result = run(session)
    assert result.issues == []
    assert result.in_transit["bank"] == {"count": 1, "amount_paise": 50000}


def test_bank_credit_different_from_the_settlement(session):
    add_order(session, "O1", 50000)
    add_payment(session, "pay_1", "O1", 50000)
    add_item(session, "pay_1", 50000, 7)
    add_bank(session, "UTR1", 47500, 7)
    result = run(session)
    assert types(result) == {"SETTLEMENT_BANK_AMOUNT_MISMATCH": 1}
    assert result.issues[0].amount_paise == 2500


def test_bank_credit_that_matches_nothing(session):
    add_bank(session, "UTR999", 12345, 7)
    assert types(run(session)) == {"UNMATCHED_BANK_CREDIT": 1}


# ---------------------------------------------------------------------------
# Refunds and chargebacks
# ---------------------------------------------------------------------------

def test_failed_refund_is_flagged_with_the_store_status(session):
    settled_clean_order(session, "O1", "pay_1", 100000)
    add_refund(session, "rfnd_1", "O1", "pay_1", 100000, status="failed")
    result = run(session)
    assert types(result) == {"REFUND_FAILED": 1}
    assert "shows the order as paid" in result.issues[0].explanation


def test_processed_refund_that_no_settlement_deducts(session):
    settled_clean_order(session, "O1", "pay_1", 100000)
    add_refund(session, "rfnd_1", "O1", "pay_1", 20000, day=8)
    session.execute(select(m.Order)).scalars().first().financial_status = "partially_refunded"
    result = run(session)
    assert types(result) == {"REFUND_NOT_DEDUCTED": 1}


def test_refund_on_a_paid_order_without_a_duplicate_is_a_status_mismatch(session):
    settled_clean_order(session, "O1", "pay_1", 100000)
    add_refund(session, "rfnd_1", "O1", "pay_1", 100000, day=8)
    add_item(session, "rfnd_1", -100000, 9, kind="refund", utr="UTR2", settlement_id="setl_2")
    assert types(run(session)) == {"ORDER_REFUND_STATUS_MISMATCH": 1}


def test_lost_chargeback_must_be_deducted_and_won_must_not(session):
    settled_clean_order(session, "O1", "pay_1", 100000)
    session.add(m.Chargeback(
        period=P, dispute_id="d_lost", gateway="razorpay", payment_id="pay_1", amount_paise=100000,
        reason="fraudulent", status="lost", opened_at=date(2026, 11, 10),
    ))
    session.add(m.Chargeback(
        period=P, dispute_id="d_won", gateway="razorpay", payment_id="pay_1", amount_paise=5000,
        reason="duplicate", status="won", opened_at=date(2026, 11, 11),
    ))
    add_item(session, "d_won", -5000, 12, kind="adjustment", utr="UTR3", settlement_id="setl_3")
    result = run(session)
    assert types(result) == {"CHARGEBACK_NOT_DEDUCTED": 1, "CHARGEBACK_WON_BUT_DEDUCTED": 1}


# ---------------------------------------------------------------------------
# Cash on delivery
# ---------------------------------------------------------------------------

def test_cod_not_remitted_is_in_transit_then_overdue(session):
    add_order(session, "O_new", 100000, method="cod", status="pending", delivered=utc(11, 25))
    add_order(session, "O_old", 150000, method="cod", status="pending", delivered=utc(11, 10))
    result = run(session)
    assert types(result) == {"COD_REMITTANCE_OVERDUE": 1}
    assert result.issues[0].order_id == "O_old"
    assert result.in_transit["cod"] == {"count": 1, "amount_paise": 100000}
    assert result.tieout["cod"]["expected"] == 250000
    assert result.tieout["cod"]["in_transit"] == 100000
    assert result.tieout["cod"]["shortfall"] == 150000


def test_cod_remitted_in_full_is_clean(session):
    add_order(session, "O1", 100000, method="cod", status="pending", delivered=utc(11, 10))
    add_cod(session, "O1", 100000, 100000)
    add_bank(session, "REF1", 100000, 17, kind="IMPS")
    result = run(session)
    assert result.issues == []
    assert result.tieout["cod"]["settled"] == 100000


def test_cod_short_remittance(session):
    add_order(session, "O1", 100000, method="cod", status="pending", delivered=utc(11, 10))
    add_cod(session, "O1", 100000, 90000)
    add_bank(session, "REF1", 90000, 17, kind="IMPS")
    result = run(session)
    assert types(result) == {"COD_SHORT_REMITTANCE": 1}
    assert result.issues[0].amount_paise == 10000
    assert result.tieout["unexplained_paise"] == 0


def test_cod_batch_missing_from_the_bank(session):
    add_order(session, "O1", 100000, method="cod", status="pending", delivered=utc(11, 10))
    add_cod(session, "O1", 100000, 100000)
    assert types(run(session)) == {"COD_BATCH_NOT_IN_BANK": 1}


def test_replacement_orders_with_zero_total_expect_no_money(session):
    add_order(session, "R1", 0, method="none", status="paid")
    result = run(session)
    assert result.issues == []
    assert result.tieout["total"]["expected"] == 0


# ---------------------------------------------------------------------------
# Saving and exporting
# ---------------------------------------------------------------------------

def test_rerunning_replaces_stored_exceptions(session):
    add_order(session, "O1", 50000)
    result = run(session)
    save_issues(session, result)
    save_issues(session, run(session))
    assert session.execute(select(func.count()).select_from(m.ExceptionRecord)).scalar_one() == 1


def test_csv_has_exactly_the_required_columns_and_positive_amounts(session, tmp_path):
    add_order(session, "O1", 50000)
    result = run(session)
    path = write_exceptions_csv(result.issues, tmp_path / "exceptions.csv")
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == CSV_COLUMNS == ["issue_type", "order_id", "payment_id", "amount", "explanation"]
    assert rows[1][0] == "PAID_WITHOUT_PAYMENT_RECORD"
    assert rows[1][3] == "500.00"


# ---------------------------------------------------------------------------
# The real November data pack
# ---------------------------------------------------------------------------

EXPECTED_NOVEMBER = {
    "COD_REMITTANCE_OVERDUE": 10,
    "COD_SHORT_REMITTANCE": 5,
    "MISSING_SETTLEMENT": 7,
    "DUPLICATE_PAYMENT": 4,
    "PAYMENT_FOR_UNKNOWN_ORDER": 6,
    "PAID_BUT_PAYMENT_FAILED": 5,
    "PAYMENT_AMOUNT_MISMATCH": 5,
    "REFUND_FAILED": 4,
    "CHARGEBACK_NOT_DEDUCTED": 2,
    "SETTLEMENT_NOT_IN_BANK": 1,
    "SETTLEMENT_BANK_AMOUNT_MISMATCH": 1,
}


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_november_data_pack_finds_every_expected_exception(session):
    load_folder(session, DATA_FOLDER)
    load_feed(session, DATA_FOLDER / "webhook_events.jsonl")
    result = reconcile(session, P)

    assert dict(types(result)) == EXPECTED_NOVEMBER
    assert result.as_of == date(2026, 12, 9)
    assert all(issue.amount_paise > 0 for issue in result.issues)
    assert result.tieout["balanced"] and result.tieout["cash_bridge"]["balanced"]
    assert result.tieout["unexplained_paise"] == 0
    assert len(result.resolved) == 4

    by_type = result.counts()
    assert by_type["SETTLEMENT_NOT_IN_BANK"]["amount_paise"] == 7972043
    assert by_type["SETTLEMENT_BANK_AMOUNT_MISMATCH"]["amount_paise"] == 25000
    assert by_type["PAYMENT_AMOUNT_MISMATCH"]["amount_paise"] == 65000


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_without_the_webhook_feed_the_boundary_payments_look_unpaid(session):
    load_folder(session, DATA_FOLDER)
    result = reconcile(session, P)
    assert types(result)["PAID_WITHOUT_PAYMENT_RECORD"] == 22
