"""JSON API: upload a month, run reconciliation, read results, export the CSV."""

import csv
import io
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from collections import deque
from time import monotonic

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import models as m
from app import alerts, ledger
from app.db import get_session
from app.ingest import IngestError, load_file
from app.reconcile import CSV_COLUMNS, PRIORITY_RANK, reconcile, rupees_text, save_issues
from app.security import require_admin
from app.webhook_state import load_feed

router = APIRouter(prefix="/api")

PERIOD_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def check_period(period: str) -> str:
    """Reject anything that is not a month like 2026-11."""
    if not PERIOD_PATTERN.match(period):
        raise HTTPException(status_code=422, detail="Period must look like 2026-11.")
    return period


def _has_orders(session: Session, period: str) -> bool:
    count = session.execute(
        select(func.count()).select_from(m.Order).where(m.Order.period == period)
    ).scalar_one()
    return count > 0


def _issue_dict(issue) -> dict:
    return {
        "issue_type": issue.issue_type,
        "priority": issue.priority,
        "order_id": issue.order_id,
        "payment_id": issue.payment_id,
        "amount": rupees_text(issue.amount_paise),
        "amount_paise": issue.amount_paise,
        "explanation": issue.explanation,
    }


def build_summary(session: Session, period: str) -> dict:
    """Run the rules and shape the result for the API and the dashboard."""
    result = reconcile(session, period)
    counts = result.counts()
    return {
        "period": period,
        "data_reaches": result.as_of.isoformat(),
        "exception_count": len(result.issues),
        "by_type": [
            {
                "issue_type": issue_type,
                "priority": next(i.priority for i in result.issues if i.issue_type == issue_type),
                "count": entry["count"],
                "amount_paise": entry["amount_paise"],
            }
            for issue_type, entry in sorted(counts.items(), key=lambda kv: -kv[1]["amount_paise"])
        ],
        "tieout": result.tieout,
        "in_transit": json.loads(json.dumps(result.in_transit, default=str)),
        "resolved": result.resolved,
        "notes": result.notes,
        "_result": result,
    }


def run_and_alert(session: Session, period: str) -> tuple:
    """Run the checks, store the exceptions and alert on anything new."""
    previous = {
        (r.issue_type, r.order_id, r.payment_id)
        for r in session.execute(
            select(m.ExceptionRecord).where(m.ExceptionRecord.period == period)
        ).scalars()
    }
    summary = build_summary(session, period)
    result = summary["_result"]
    save_issues(session, result)
    status = alerts.alert_for_run(period, result.issues, previous, summary["tieout"]["balanced"])
    return summary, status


@router.get("/periods")
def list_periods(session: Session = Depends(get_session)):
    """Months that have data loaded."""
    rows = session.execute(
        select(m.Order.period, func.count()).group_by(m.Order.period).order_by(m.Order.period)
    ).all()
    return {"periods": [{"period": p, "orders": n} for p, n in rows]}


@router.post("/periods/{period}/upload", dependencies=[Depends(require_admin)])
async def upload_files(
    period: str,
    files: list[UploadFile] = File(...),
    run: bool = Form(True),
    session: Session = Depends(get_session),
):
    """Load CSV files (type detected from columns) and an optional webhook .jsonl feed."""
    check_period(period)
    loaded = []
    with tempfile.TemporaryDirectory() as tmp:
        for upload in files:
            name = Path(upload.filename or "upload").name
            target = Path(tmp) / name
            size = 0
            with open(target, "wb") as handle:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail=f"{name} is too large.")
                    handle.write(chunk)
            lower = name.lower()
            if lower.endswith(".csv"):
                try:
                    r = load_file(session, target, period)
                    loaded.append({
                        "file": name, "kind": r.kind, "rows_read": r.rows_read,
                        "rows_loaded": r.rows_loaded, "rows_skipped": r.rows_skipped,
                        "problems": r.problems,
                    })
                except IngestError as error:
                    loaded.append({"file": name, "kind": "unrecognised", "problems": [str(error)]})
            elif lower.endswith(".jsonl"):
                fed = load_feed(session, target)
                loaded.append({
                    "file": name, "kind": "webhook_feed", "rows_read": fed.read,
                    "rows_loaded": fed.applied, "rows_skipped": fed.rejected,
                    "problems": fed.problems,
                })
            else:
                loaded.append({"file": name, "kind": "unsupported", "problems": ["Only .csv and .jsonl files are accepted."]})

    response: dict = {"period": period, "files": loaded}
    if run and _has_orders(session, period):
        summary, alert_status = run_and_alert(session, period)
        response["exception_count"] = summary["exception_count"]
        response["balanced"] = summary["tieout"]["balanced"]
        response["alert"] = alert_status
    return response


@router.post("/periods/{period}/reconcile", dependencies=[Depends(require_admin)])
def run_reconcile(period: str, session: Session = Depends(get_session)):
    """Run the rules again on what is already loaded and store the exceptions."""
    check_period(period)
    if not _has_orders(session, period):
        raise HTTPException(status_code=404, detail=f"No orders loaded for {period}.")
    summary, alert_status = run_and_alert(session, period)
    summary.pop("_result")
    summary["alert"] = alert_status
    return summary


@router.post("/alerts/test", dependencies=[Depends(require_admin)])
def test_alert():
    """Send one test message so the Telegram connection can be checked."""
    return {"alert": alerts.send_test_message()}


@router.get("/periods/{period}/summary")
def get_summary(period: str, session: Session = Depends(get_session)):
    """Tie-out, in-transit money, resolved items and counts per issue type."""
    check_period(period)
    if not _has_orders(session, period):
        raise HTTPException(status_code=404, detail=f"No orders loaded for {period}.")
    summary = build_summary(session, period)
    summary.pop("_result")
    return summary


def _stored_exceptions(
    session: Session, period: str, issue_type: Optional[str] = None, priority: Optional[str] = None
) -> list:
    query = select(m.ExceptionRecord).where(m.ExceptionRecord.period == period)
    if issue_type:
        query = query.where(m.ExceptionRecord.issue_type == issue_type.upper())
    if priority:
        query = query.where(m.ExceptionRecord.priority == priority.upper())
    rows = session.execute(query).scalars().all()
    return sorted(
        rows,
        key=lambda r: (PRIORITY_RANK.get(r.priority, 9), -r.amount_paise, r.issue_type, r.order_id, r.payment_id),
    )


@router.get("/periods/{period}/exceptions")
def list_exceptions(
    period: str,
    issue_type: Optional[str] = None,
    priority: Optional[str] = None,
    session: Session = Depends(get_session),
):
    """Stored exceptions, most important first."""
    check_period(period)
    rows = _stored_exceptions(session, period, issue_type, priority)
    return {
        "period": period,
        "count": len(rows),
        "exceptions": [
            {
                "issue_type": r.issue_type,
                "priority": r.priority,
                "order_id": r.order_id,
                "payment_id": r.payment_id,
                "amount": rupees_text(r.amount_paise),
                "amount_paise": r.amount_paise,
                "explanation": r.explanation,
            }
            for r in rows
        ],
    }


@router.get("/periods/{period}/exceptions.csv")
def export_exceptions(period: str, session: Session = Depends(get_session)):
    """exceptions.csv with exactly the columns the brief asks for."""
    check_period(period)
    rows = _stored_exceptions(session, period)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for r in rows:
        writer.writerow([r.issue_type, r.order_id, r.payment_id, rupees_text(r.amount_paise), r.explanation])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="exceptions_{period}.csv"'},
    )


# ----------------------------------------------------------------------------
# Ask the Ledger
# ----------------------------------------------------------------------------

ASK_LIMIT_PER_MINUTE = 30
_ask_times: deque = deque()


class AskBody(BaseModel):
    question: str = Field(min_length=3, max_length=300)


def _ask_allowed() -> bool:
    """A small global limit so the public endpoint cannot burn the model quota."""
    now = monotonic()
    while _ask_times and now - _ask_times[0] > 60:
        _ask_times.popleft()
    if len(_ask_times) >= ASK_LIMIT_PER_MINUTE:
        return False
    _ask_times.append(now)
    return True


@router.post("/periods/{period}/ask")
def ask_the_ledger(period: str, body: AskBody, session: Session = Depends(get_session)):
    """Answer a plain English question. The model only picks a function, code computes the numbers."""
    check_period(period)
    if not _has_orders(session, period):
        raise HTTPException(status_code=404, detail=f"No orders loaded for {period}.")
    if not _ask_allowed():
        raise HTTPException(status_code=429, detail="Too many questions. Try again in a minute.")
    return ledger.ask(session, period, body.question)