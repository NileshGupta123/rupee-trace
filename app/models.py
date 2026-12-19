"""Database tables for RupeeTrace.

Rules used everywhere:
- All money is stored as integer paise (1 rupee = 100 paise). No floats.
- All timestamps are stored in UTC.
- Every business table carries a `period` such as "2026-11", so a new month
  can be loaded next to old ones without touching existing rows.
"""

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    """Current time in UTC (timezone aware)."""
    return datetime.now(timezone.utc)


class FileLoad(Base):
    """Audit trail of every file that was ingested."""

    __tablename__ = "file_loads"

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    filename: Mapped[str] = mapped_column(String(255))
    rows_loaded: Mapped[int] = mapped_column(default=0)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Order(Base):
    """An order as the store sees it."""

    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("period", "order_id", name="uq_orders"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    order_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    customer_email: Mapped[Optional[str]] = mapped_column(String(255))
    subtotal_paise: Mapped[int] = mapped_column(BigInteger)
    discount_paise: Mapped[int] = mapped_column(BigInteger)
    shipping_paise: Mapped[int] = mapped_column(BigInteger)
    total_paise: Mapped[int] = mapped_column(BigInteger)
    payment_method: Mapped[str] = mapped_column(String(16))
    gateway: Mapped[Optional[str]] = mapped_column(String(16))
    financial_status: Mapped[str] = mapped_column(String(24))
    fulfillment_status: Mapped[Optional[str]] = mapped_column(String(24))
    delivery_status: Mapped[Optional[str]] = mapped_column(String(24))
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    tags: Mapped[Optional[str]] = mapped_column(String(255))


class Payment(Base):
    """A payment attempt from either gateway, normalised to one shape."""

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("period", "gateway", "payment_id", name="uq_payments"),
        Index("ix_payments_order", "period", "order_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    gateway: Mapped[str] = mapped_column(String(16))
    payment_id: Mapped[str] = mapped_column(String(64), index=True)
    order_id: Mapped[str] = mapped_column(String(32))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16))  # captured | failed
    method: Mapped[Optional[str]] = mapped_column(String(24))
    fee_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    tax_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Refund(Base):
    """A refund issued through a gateway."""

    __tablename__ = "refunds"
    __table_args__ = (UniqueConstraint("period", "refund_id", name="uq_refunds"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    refund_id: Mapped[str] = mapped_column(String(64), index=True)
    gateway: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[str] = mapped_column(String(32), index=True)
    payment_id: Mapped[str] = mapped_column(String(64))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16))  # processed | failed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Chargeback(Base):
    """A customer dispute."""

    __tablename__ = "chargebacks"
    __table_args__ = (UniqueConstraint("period", "dispute_id", name="uq_chargebacks"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    dispute_id: Mapped[str] = mapped_column(String(64), index=True)
    gateway: Mapped[str] = mapped_column(String(16))
    payment_id: Mapped[str] = mapped_column(String(64))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))  # open | won | lost
    opened_at: Mapped[date] = mapped_column(Date)


class SettlementItem(Base):
    """One line inside a gateway settlement batch."""

    __tablename__ = "settlement_items"
    __table_args__ = (
        Index("ix_settlement_entity", "period", "gateway", "entity_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    gateway: Mapped[str] = mapped_column(String(16))
    settlement_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # payment | refund | adjustment
    entity_id: Mapped[str] = mapped_column(String(64))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    fee_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    tax_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    settled_on: Mapped[date] = mapped_column(Date)
    utr: Mapped[str] = mapped_column(String(64), index=True)


class CodRemittance(Base):
    """Cash-on-delivery money sent back by a courier."""

    __tablename__ = "cod_remittances"
    __table_args__ = (Index("ix_cod_order", "period", "order_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    courier: Mapped[str] = mapped_column(String(32))
    awb: Mapped[str] = mapped_column(String(32))
    order_id: Mapped[str] = mapped_column(String(32))
    collected_paise: Mapped[int] = mapped_column(BigInteger)
    remitted_paise: Mapped[int] = mapped_column(BigInteger)
    remittance_ref: Mapped[str] = mapped_column(String(64), index=True)
    remittance_date: Mapped[date] = mapped_column(Date)


class BankTxn(Base):
    """One line of the company bank statement."""

    __tablename__ = "bank_txns"

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    txn_date: Mapped[date] = mapped_column(Date)
    narration: Mapped[str] = mapped_column(String(255))
    credit_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    debit_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    balance_paise: Mapped[Optional[int]] = mapped_column(BigInteger)
    ref_kind: Mapped[Optional[str]] = mapped_column(String(8))  # NEFT | IMPS
    ref: Mapped[Optional[str]] = mapped_column(String(64), index=True)


class WebhookEvent(Base):
    """Every webhook request we received, kept for audit and idempotency."""

    __tablename__ = "webhook_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    event_type: Mapped[Optional[str]] = mapped_column(String(32))
    gateway: Mapped[Optional[str]] = mapped_column(String(16))
    payment_id: Mapped[Optional[str]] = mapped_column(String(64))
    order_id: Mapped[Optional[str]] = mapped_column(String(32))
    refund_id: Mapped[Optional[str]] = mapped_column(String(64))
    amount_paise: Mapped[Optional[int]] = mapped_column(BigInteger)
    event_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    signature_valid: Mapped[bool] = mapped_column(Boolean, default=False)
    outcome: Mapped[str] = mapped_column(String(16))  # applied | duplicate | stale | rejected
    raw_body: Mapped[str] = mapped_column(Text)


class WebhookPaymentState(Base):
    """Provisional payment state derived from webhooks (not proof of receipt)."""

    __tablename__ = "webhook_payment_states"
    __table_args__ = (
        UniqueConstraint("gateway", "payment_id", name="uq_webhook_payment"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    gateway: Mapped[str] = mapped_column(String(16))
    payment_id: Mapped[str] = mapped_column(String(64), index=True)
    order_id: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    state: Mapped[str] = mapped_column(String(16))  # captured | failed
    amount_paise: Mapped[Optional[int]] = mapped_column(BigInteger)
    last_event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WebhookRefundState(Base):
    """Provisional refund state derived from webhooks."""

    __tablename__ = "webhook_refund_states"
    __table_args__ = (
        UniqueConstraint("gateway", "refund_id", name="uq_webhook_refund"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    gateway: Mapped[str] = mapped_column(String(16))
    refund_id: Mapped[str] = mapped_column(String(64), index=True)
    payment_id: Mapped[Optional[str]] = mapped_column(String(64))
    order_id: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    state: Mapped[str] = mapped_column(String(16))  # processed | failed
    amount_paise: Mapped[Optional[int]] = mapped_column(BigInteger)
    last_event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExceptionRecord(Base):
    """One problem found by the reconciliation rules."""

    __tablename__ = "exceptions"
    __table_args__ = (
        UniqueConstraint(
            "period", "issue_type", "order_id", "payment_id", name="uq_exceptions"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    issue_type: Mapped[str] = mapped_column(String(48), index=True)
    priority: Mapped[str] = mapped_column(String(8))  # HIGH | MEDIUM | LOW
    order_id: Mapped[str] = mapped_column(String(32), default="")
    payment_id: Mapped[str] = mapped_column(String(64), default="")
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    explanation: Mapped[str] = mapped_column(Text)
    evidence: Mapped[Optional[str]] = mapped_column(Text)  # JSON text
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)