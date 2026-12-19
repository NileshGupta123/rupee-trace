"""FastAPI entry point for RupeeTrace."""

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_session, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create tables on startup."""
    init_db()
    yield


app = FastAPI(
    title="RupeeTrace",
    description="Traces every rupee: orders, gateways, settlements, COD and the bank.",
    lifespan=lifespan,
)


@app.get("/health")
def health(session: Session = Depends(get_session)) -> dict:
    """Confirm the app and the database are reachable."""
    session.execute(text("SELECT 1"))
    return {"status": "ok", "app": "RupeeTrace"}