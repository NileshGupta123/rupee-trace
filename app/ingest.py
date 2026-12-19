"""Load the finance input files (CSV) into the database.

Every loader converts units while it reads, so the rest of the system never
has to think about them:
- money is converted to integer paise (Razorpay already sends paise,
  everything else sends rupees),
- every timestamp is converted to UTC (Razorpay sends Unix UTC, Cashfree and
  the store send IST).

Loading is idempotent: loading the same file for the same period twice
replaces the earlier rows instead of duplicating them.

Run from the command line:
    python -m app.ingest data/2026-11
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd
from sqlalchemy import delete, insert
from sqlalchemy.orm import Session

from app import models as m

IST = timezone(timedelta(hours=5, minutes=30))
UTC = timezone.utc

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

STATUS_MAP = {"success": "captured", "captured": "captured", "failed": "failed"}

NEFT_REF = re.compile(r"^NEFT/(UTR[0-9A-Za-z]+)/", re.IGNORECASE)
IMPS_REF = re.compile(r"^IMPS/([A-Za-z0-9_-]+)/", re.IGNORECASE)
PERIOD_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

CHUNK_SIZE = 1000
MAX_PROBLEMS_KEPT = 10


class IngestError(ValueError):
    """Raised when a file cannot be loaded at all."""


# ----------------------------------------------------------------------------
# Small parsing helpers
# ----------------------------------------------------------------------------

def to_paise(value: Any) -> int:
    """Convert a rupee amount such as '1,234.50' to integer paise."""
    text = str(value).strip().replace(",", "")
    if text == "":
        raise ValueError("empty money value")
    return int((Decimal(text) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_paise_or_zero(value: Any) -> int:
    """Like to_paise, but an empty cell means zero."""
    return 0 if str(value).strip() == "" else to_paise(value)


def paise_as_is(value: Any) -> int:
    """Read an amount that is already in paise (must be a whole number)."""
    text = str(value).strip()
    if text == "":
        raise ValueError("empty paise value")
    number = Decimal(text)
    if number != number.to_integral_value():
        raise ValueError(f"paise value is not a whole number: {text}")
    return int(number)


def paise_as_is_or_zero(value: Any) -> int:
    """Like paise_as_is, but an empty cell means zero."""
    return 0 if str(value).strip() == "" else paise_as_is(value)


def parse_iso(value: Any) -> datetime:
    """Parse an ISO 8601 timestamp to UTC. A timestamp without offset is IST."""
    parsed = datetime.fromisoformat(str(value).strip())
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(UTC)


def parse_iso_optional(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp, or return None for an empty cell."""
    return None if str(value).strip() == "" else parse_iso(value)


def parse_unix(value: Any) -> datetime:
    """Parse a Unix timestamp (seconds, UTC)."""
    return datetime.fromtimestamp(int(str(value).strip()), tz=UTC)


def parse_cashfree_time(value: Any) -> datetime:
    """Parse 'DD-MM-YYYY HH:MM:SS' written in IST and return UTC."""
    parsed = datetime.strptime(str(value).strip(), "%d-%m-%Y %H:%M:%S")
    return parsed.replace(tzinfo=IST).astimezone(UTC)


def parse_iso_date(value: Any) -> date:
    """Parse 'YYYY-MM-DD' (extra time text after the date is ignored)."""
    return date.fromisoformat(str(value).strip()[:10])


def parse_slash_date(value: Any) -> date:
    """Parse 'DD/MM/YYYY'."""
    return datetime.strptime(str(value).strip(), "%d/%m/%Y").date()


def parse_bank_date(value: Any) -> date:
    """Parse 'DD-Mon-YYYY' without depending on the machine locale."""
    day, month, year = str(value).strip().split("-")
    return date(int(year), MONTHS[month.lower()], int(day))


def bank_reference(narration: str) -> tuple[Optional[str], Optional[str]]:
    """Return (kind, reference) for NEFT settlement and IMPS remittance lines."""
    neft = NEFT_REF.match(narration)
    if neft:
        return "NEFT", neft.group(1).upper()
    imps = IMPS_REF.match(narration)
    if imps:
        return "IMPS", imps.group(1).upper()
    return None, None


def required_text(value: Any, label: str) -> str:
    """Return stripped text and fail when it is empty."""
    text = str(value).strip()
    if text == "":
        raise ValueError(f"missing {label}")
    return text


def text_or_none(value: Any) -> Optional[str]:
    """Return stripped text, or None for an empty cell."""
    text = str(value).strip()
    return text if text else None


# ----------------------------------------------------------------------------
# One builder per file type. Each turns one CSV row into one table row.
# ----------------------------------------------------------------------------

def build_order(r: dict, period: str) -> dict:
    return {
        "period": period,
        "order_id": required_text(r["order_id"], "order_id"),
        "created_at": parse_iso(r["created_at"]),
        "customer_email": text_or_none(r.get("customer_email", "")),
        "subtotal_paise": to_paise(r["subtotal"]),
        "discount_paise": to_paise_or_zero(r["discount"]),
        "shipping_paise": to_paise_or_zero(r["shipping"]),
        "total_paise": to_paise(r["total"]),
        "payment_method": required_text(r["payment_method"], "payment_method").lower(),
        "gateway": (text_or_none(r.get("gateway", "")) or "").lower() or None,
        "financial_status": required_text(r["financial_status"], "financial_status").lower(),
        "fulfillment_status": text_or_none(r.get("fulfillment_status", "")),
        "delivery_status": text_or_none(r.get("delivery_status", "")),
        "delivered_at": parse_iso_optional(r.get("delivered_at", "")),
        "tags": text_or_none(r.get("tags", "")),
    }


def build_razorpay_payment(r: dict, period: str) -> dict:
    status = required_text(r["status"], "status").lower()
    return {
        "period": period,
        "gateway": "razorpay",
        "payment_id": required_text(r["id"], "payment id"),
        "order_id": required_text(r["order_receipt"], "order_receipt"),
        "amount_paise": paise_as_is(r["amount"]),
        "status": STATUS_MAP.get(status, status),
        "method": text_or_none(r.get("method", "")),
        "fee_paise": paise_as_is_or_zero(r.get("fee", "")),
        "tax_paise": paise_as_is_or_zero(r.get("tax", "")),
        "created_at": parse_unix(r["created_at"]),
    }


def build_cashfree_payment(r: dict, period: str) -> dict:
    status = required_text(r["payment_status"], "payment_status").lower()
    return {
        "period": period,
        "gateway": "cashfree",
        "payment_id": required_text(r["cf_payment_id"], "payment id"),
        "order_id": required_text(r["order_id"], "order_id"),
        "amount_paise": to_paise(r["payment_amount"]),
        "status": STATUS_MAP.get(status, status),
        "method": text_or_none(r.get("payment_group", "")),
        "fee_paise": to_paise_or_zero(r.get("service_charge", "")),
        "tax_paise": to_paise_or_zero(r.get("service_tax", "")),
        "created_at": parse_cashfree_time(r["payment_time"]),
    }


def build_refund(r: dict, period: str) -> dict:
    return {
        "period": period,
        "refund_id": required_text(r["refund_id"], "refund_id"),
        "gateway": required_text(r["gateway"], "gateway").lower(),
        "order_id": required_text(r["order_id"], "order_id"),
        "payment_id": required_text(r["payment_id"], "payment_id"),
        "amount_paise": to_paise(r["amount"]),
        "status": required_text(r["status"], "status").lower(),
        "created_at": parse_iso(r["created_at"]),
    }


def build_chargeback(r: dict, period: str) -> dict:
    return {
        "period": period,
        "dispute_id": required_text(r["dispute_id"], "dispute_id"),
        "gateway": required_text(r["gateway"], "gateway").lower(),
        "payment_id": required_text(r["payment_id"], "payment_id"),
        "amount_paise": to_paise(r["amount"]),
        "reason": text_or_none(r.get("reason", "")),
        "status": required_text(r["status"], "status").lower(),
        "opened_at": parse_iso_date(r["opened_at"]),
    }


def build_razorpay_settlement(r: dict, period: str) -> dict:
    return {
        "period": period,
        "gateway": "razorpay",
        "settlement_id": required_text(r["settlement_id"], "settlement_id"),
        "kind": required_text(r["type"], "type").lower(),
        "entity_id": required_text(r["entity_id"], "entity_id"),
        "amount_paise": paise_as_is(r["amount"]),
        "fee_paise": paise_as_is_or_zero(r.get("fee", "")),
        "tax_paise": paise_as_is_or_zero(r.get("tax", "")),
        "settled_on": parse_iso_date(r["settled_on"]),
        "utr": required_text(r["utr"], "utr").upper(),
    }


def build_cashfree_settlement(r: dict, period: str) -> dict:
    return {
        "period": period,
        "gateway": "cashfree",
        "settlement_id": required_text(r["settlement_id"], "settlement_id"),
        "kind": required_text(r["transfer_type"], "transfer_type").lower(),
        "entity_id": required_text(r["reference_id"], "reference_id"),
        "amount_paise": to_paise(r["amount"]),
        "fee_paise": to_paise_or_zero(r.get("service_charge", "")),
        "tax_paise": to_paise_or_zero(r.get("service_tax", "")),
        "settled_on": parse_slash_date(r["settlement_date"]),
        "utr": required_text(r["utr_no"], "utr_no").upper(),
    }


def build_cod_remittance(r: dict, period: str) -> dict:
    return {
        "period": period,
        "courier": required_text(r["courier"], "courier"),
        "awb": required_text(r["awb"], "awb"),
        "order_id": required_text(r["order_id"], "order_id"),
        "collected_paise": to_paise(r["cod_collected"]),
        "remitted_paise": to_paise(r["remitted_amount"]),
        "remittance_ref": required_text(r["remittance_ref"], "remittance_ref").upper(),
        "remittance_date": parse_iso_date(r["remittance_date"]),
    }


def build_bank_txn(r: dict, period: str) -> dict:
    narration = required_text(r["narration"], "narration")
    ref_kind, ref = bank_reference(narration)
    balance = str(r.get("balance", "")).strip()
    return {
        "period": period,
        "txn_date": parse_bank_date(r["date"]),
        "narration": narration,
        "credit_paise": to_paise_or_zero(r.get("credit", "")),
        "debit_paise": to_paise_or_zero(r.get("debit", "")),
        "balance_paise": to_paise(balance) if balance else None,
        "ref_kind": ref_kind,
        "ref": ref,
    }


# ----------------------------------------------------------------------------
# File specifications
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Spec:
    """Describes one kind of input file."""

    kind: str
    model: type
    required: frozenset
    build: Callable[[dict, str], dict]
    gateway: Optional[str] = None  # limits the reload scope to one gateway
    unique: Optional[Callable[[dict], tuple]] = None


SPECS: list[Spec] = [
    Spec(
        "store_orders", m.Order,
        frozenset({"order_id", "created_at", "subtotal", "discount", "shipping", "total",
                   "payment_method", "financial_status"}),
        build_order,
        unique=lambda row: (row["order_id"],),
    ),
    Spec(
        "razorpay_payments", m.Payment,
        frozenset({"id", "order_receipt", "amount", "status", "created_at"}),
        build_razorpay_payment, gateway="razorpay",
        unique=lambda row: (row["gateway"], row["payment_id"]),
    ),
    Spec(
        "cashfree_payments", m.Payment,
        frozenset({"cf_payment_id", "order_id", "payment_amount", "payment_status", "payment_time"}),
        build_cashfree_payment, gateway="cashfree",
        unique=lambda row: (row["gateway"], row["payment_id"]),
    ),
    Spec(
        "refunds", m.Refund,
        frozenset({"refund_id", "gateway", "order_id", "payment_id", "amount", "status", "created_at"}),
        build_refund,
        unique=lambda row: (row["refund_id"],),
    ),
    Spec(
        "chargebacks", m.Chargeback,
        frozenset({"dispute_id", "gateway", "payment_id", "amount", "status", "opened_at"}),
        build_chargeback,
        unique=lambda row: (row["dispute_id"],),
    ),
    Spec(
        "razorpay_settlements", m.SettlementItem,
        frozenset({"settlement_id", "type", "entity_id", "amount", "settled_on", "utr"}),
        build_razorpay_settlement, gateway="razorpay",
    ),
    Spec(
        "cashfree_settlements", m.SettlementItem,
        frozenset({"settlement_id", "transfer_type", "reference_id", "amount",
                   "settlement_date", "utr_no"}),
        build_cashfree_settlement, gateway="cashfree",
    ),
    Spec(
        "cod_remittances", m.CodRemittance,
        frozenset({"courier", "awb", "order_id", "cod_collected", "remitted_amount",
                   "remittance_ref", "remittance_date"}),
        build_cod_remittance,
    ),
    Spec(
        "bank_statement", m.BankTxn,
        frozenset({"date", "narration", "credit", "debit"}),
        build_bank_txn,
    ),
]


def detect_spec(columns: list[str]) -> Optional[Spec]:
    """Find the file type from its column names (file names do not matter)."""
    column_set = {c.strip() for c in columns}
    for spec in SPECS:
        if spec.required <= column_set:
            return spec
    return None


# ----------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------

@dataclass
class IngestResult:
    """Outcome of loading one file."""

    kind: str
    filename: str
    rows_read: int = 0
    rows_loaded: int = 0
    rows_skipped: int = 0
    duplicates_dropped: int = 0
    problems: list[str] = field(default_factory=list)


def _read_csv(path: Path) -> pd.DataFrame:
    """Read every cell as text so no value is silently changed."""
    frame = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    frame.columns = [c.strip() for c in frame.columns]
    return frame


def _clear_previous_rows(session: Session, spec: Spec, period: str) -> None:
    """Delete rows from an earlier load of the same file type and period."""
    statement = delete(spec.model).where(spec.model.period == period)
    if spec.gateway is not None:
        statement = statement.where(spec.model.gateway == spec.gateway)
    session.execute(statement)


def load_file(
    session: Session, path: Path, period: str, kind: Optional[str] = None
) -> IngestResult:
    """Load one CSV file for a period. The file type is detected from its columns."""
    if not PERIOD_PATTERN.match(period):
        raise IngestError(f"Period must look like 2026-11, got '{period}'.")

    path = Path(path)
    frame = _read_csv(path)

    if kind is None:
        spec = detect_spec(list(frame.columns))
        if spec is None:
            raise IngestError(
                f"{path.name}: unrecognised file. Columns found: {', '.join(frame.columns)}"
            )
    else:
        spec = next((s for s in SPECS if s.kind == kind), None)
        if spec is None:
            raise IngestError(f"Unknown file kind '{kind}'.")
        missing = sorted(spec.required - set(frame.columns))
        if missing:
            raise IngestError(f"{path.name}: missing columns {', '.join(missing)}")

    result = IngestResult(kind=spec.kind, filename=path.name, rows_read=len(frame))
    rows: list[dict] = []
    seen: set = set()

    for line_number, record in enumerate(frame.to_dict("records"), start=2):
        try:
            row = spec.build(record, period)
        except (ValueError, KeyError, ArithmeticError) as error:
            result.rows_skipped += 1
            if len(result.problems) < MAX_PROBLEMS_KEPT:
                result.problems.append(f"line {line_number}: {error}")
            continue
        if spec.unique is not None:
            key = spec.unique(row)
            if key in seen:
                result.duplicates_dropped += 1
                if len(result.problems) < MAX_PROBLEMS_KEPT:
                    result.problems.append(f"line {line_number}: duplicate key {key}, kept the first")
                continue
            seen.add(key)
        rows.append(row)

    try:
        _clear_previous_rows(session, spec, period)
        for start in range(0, len(rows), CHUNK_SIZE):
            session.execute(insert(spec.model), rows[start:start + CHUNK_SIZE])
        session.add(
            m.FileLoad(
                period=period, kind=spec.kind, filename=path.name, rows_loaded=len(rows)
            )
        )
        session.commit()
    except Exception:
        session.rollback()
        raise

    result.rows_loaded = len(rows)
    return result


def load_folder(session: Session, folder: Path, period: Optional[str] = None) -> list[IngestResult]:
    """Load every recognised CSV file in a folder. The folder name is the period."""
    folder = Path(folder)
    if not folder.is_dir():
        raise IngestError(f"Folder not found: {folder}")
    period = period or folder.name

    results: list[IngestResult] = []
    for path in sorted(folder.glob("*.csv")):
        try:
            results.append(load_file(session, path, period))
        except IngestError as error:
            results.append(
                IngestResult(kind="unrecognised", filename=path.name, problems=[str(error)])
            )
    return results


def format_results(results: list[IngestResult]) -> str:
    """Render the load results as a plain text table."""
    header = f"{'file':28} {'kind':22} {'read':>6} {'loaded':>7} {'skipped':>8} {'dupes':>6}"
    lines = [header, "-" * len(header)]
    for r in results:
        lines.append(
            f"{r.filename:28} {r.kind:22} {r.rows_read:>6} {r.rows_loaded:>7} "
            f"{r.rows_skipped:>8} {r.duplicates_dropped:>6}"
        )
        for problem in r.problems:
            lines.append(f"    ! {problem}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Command line entry point: python -m app.ingest <folder> [period]"""
    from app.db import SessionLocal, init_db

    if len(argv) < 2:
        print("Usage: python -m app.ingest <folder> [period]")
        return 2
    folder = Path(argv[1])
    period = argv[2] if len(argv) > 2 else None

    init_db()
    with SessionLocal() as session:
        print(format_results(load_folder(session, folder, period)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))