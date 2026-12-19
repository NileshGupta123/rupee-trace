"""RupeeTrace web application."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import router as api_router
from app.db import init_db
from app.webhooks import router as webhook_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create the tables once when the server starts."""
    init_db()
    yield


app = FastAPI(title="RupeeTrace", version="0.1.0", lifespan=lifespan)
app.include_router(webhook_router)
app.include_router(api_router)


@app.get("/health")
def health():
    """Liveness check for the host."""
    return {"status": "ok"}