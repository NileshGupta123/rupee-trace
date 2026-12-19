"""Tests for the ingestion loaders: unit conversions and a full load of the real data pack."""

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import models as m
from app.db import Base
from app.ingest import (
    IngestError,
    bank_reference,
    detect_spec,
    load_file,
    load_folder,
    parse_bank_date,
    parse_cashfree_time,
    parse_iso,
    parse_unix,
    to_paise,
)

DATA_FOLDER = Path(__file__).resolve().parents[1] / "data" / "2026-11"
PERIOD = "2026-11"


# ---------------------------------------------------------------------------
# Unit conversions
# ---------------------------------------------------------------------------

def test_to_paise_is_exact_for_rupee_strings():
    assert to_paise("799.20") == 79920
    assert to_paise("3,237.30") == 323730
    assert to_paise("0.1") == 10
    assert to_paise("1") == 100


def test_to_paise_rejects_empty_values():
    with pytest.raises(ValueError):
        to_paise("")


def test_cashfree_time_is_converted_from_ist_to_utc():
    assert parse_cashfree_time("01-11-2026 05:30:00").replace(tzinfo=None) == datetime(2026, 11, 1, 0, 0, 0)


def test_store_timestamp_is_converted_from_ist_to_utc():
    parsed = parse_iso("2026-11-01T00:01:32+05:30")
    assert parsed.replace(tzinfo=None) == datetime(2026, 10, 31, 18, 31, 32)


def test_unix_timestamp_is_read_as_utc():
    assert parse_unix("0").replace(tzinfo=None) == datetime(1970, 1, 1)


def test_bank_date_parsing():
    assert parse_bank_date("02-Nov-2026") == date(2026, 11, 2)


def test_bank_reference_extraction():
    assert bank_reference("NEFT/UTR128753348080/CASHFREE PAYMENTS INDIA") == ("NEFT", "UTR128753348080")
    assert bank_reference("IMPS/XPR-REM-81364/XPRESSBEES COD REMIT") == ("IMPS", "XPR-REM-81364")
    assert bank_reference("NEFT/VENDOR PAYMENT/PACKAGING") == (None, None)
    assert bank_reference("IMPS/COURIER CHARGES") == (None, None)


def test_file_type_is_detected_from_columns_not_names():
    assert detect_spec(["id", "order_receipt", "amount", "status", "created_at"]).kind == "razorpay_payments"
    assert detect_spec(["cf_payment_id", "order_id", "payment_amount", "payment_status", "payment_time"]).kind == "cashfree_payments"
    assert detect_spec(["unknown", "columns"]) is None


# ---------------------------------------------------------------------------
# Loading the real data pack into a throw-away in-memory database
# ---------------------------------------------------------------------------

@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db_session:
        yield db_session


def _count(session, model, **filters):
    statement = select(func.count()).select_from(model)
    for column, value in filters.items():
        statement = statement.where(getattr(model, column) == value)
    return session.execute(statement).scalar_one()


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_full_data_pack_loads_with_expected_row_counts(session):
    results = load_folder(session, DATA_FOLDER)

    assert all(r.rows_skipped == 0 for r in results)
    assert all(r.duplicates_dropped == 0 for r in results)
    assert _count(session, m.Order) == 5000
    assert _count(session, m.Payment, gateway="razorpay") == 2506
    assert _count(session, m.Payment, gateway="cashfree") == 1041
    assert _count(session, m.Refund) == 48
    assert _count(session, m.Chargeback) == 6
    assert _count(session, m.SettlementItem, gateway="razorpay") == 2409
    assert _count(session, m.SettlementItem, gateway="cashfree") == 994
    assert _count(session, m.CodRemittance) == 1413
    assert _count(session, m.BankTxn) == 227


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_known_rows_are_converted_correctly(session):
    load_folder(session, DATA_FOLDER)

    order = session.execute(select(m.Order).where(m.Order.order_id == "PG101533")).scalar_one()
    assert order.total_paise == 79920
    assert order.subtotal_paise == 99900
    assert order.discount_paise == 19980

    payment = session.execute(
        select(m.Payment).where(m.Payment.payment_id == "pay_Lr9HXVJYqVwKiR")
    ).scalar_one()
    assert payment.amount_paise == 64900
    assert payment.status == "captured"
    expected = datetime.fromtimestamp(1793489711, tz=timezone.utc).replace(tzinfo=None)
    assert payment.created_at.replace(tzinfo=None) == expected

    cashfree = session.execute(
        select(m.Payment).where(m.Payment.payment_id == "1089658079")
    ).scalar_one()
    assert cashfree.amount_paise == 323730
    assert cashfree.fee_paise == 6151
    assert cashfree.created_at.replace(tzinfo=None) == datetime(2026, 10, 31, 18, 53, 16)


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_bank_references_are_extracted_only_for_settlements_and_remittances(session):
    load_folder(session, DATA_FOLDER)

    neft = _count(session, m.BankTxn, ref_kind="NEFT")
    imps = _count(session, m.BankTxn, ref_kind="IMPS")
    assert neft == 63
    assert imps == 124


@pytest.mark.skipif(not DATA_FOLDER.exists(), reason="data pack not present")
def test_loading_twice_does_not_duplicate_rows(session):
    load_folder(session, DATA_FOLDER)
    load_folder(session, DATA_FOLDER)

    assert _count(session, m.Order) == 5000
    assert _count(session, m.Payment) == 2506 + 1041
    assert _count(session, m.SettlementItem) == 2409 + 994


def test_bad_rows_are_skipped_and_reported(session, tmp_path):
    csv_path = tmp_path / "any_name.csv"
    csv_path.write_text(
        "refund_id,gateway,order_id,payment_id,amount,status,created_at\n"
        "r1,razorpay,PG1,pay_1,100.00,processed,2026-11-05T10:00:00+05:30\n"
        "r2,razorpay,PG2,pay_2,not-a-number,processed,2026-11-05T10:00:00+05:30\n"
        "r1,razorpay,PG1,pay_1,100.00,processed,2026-11-05T10:00:00+05:30\n"
    )
    result = load_file(session, csv_path, PERIOD)

    assert result.kind == "refunds"
    assert result.rows_loaded == 1
    assert result.rows_skipped == 1
    assert result.duplicates_dropped == 1
    assert _count(session, m.Refund) == 1


def test_unrecognised_file_raises_clear_error(session, tmp_path):
    csv_path = tmp_path / "mystery.csv"
    csv_path.write_text("a,b,c\n1,2,3\n")
    with pytest.raises(IngestError):
        load_file(session, csv_path, PERIOD)


def test_invalid_period_is_rejected(session, tmp_path):
    csv_path = tmp_path / "x.csv"
    csv_path.write_text("a\n1\n")
    with pytest.raises(IngestError):
        load_file(session, csv_path, "November")