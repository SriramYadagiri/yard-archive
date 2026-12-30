"""
api.py — thin FastAPI wrapper around rerank.search_moments(), hardened for
public deployment: locked-down CORS, per-IP rate limiting, a global daily
cap, and basic input validation, since every request costs real OpenAI API
money.
"""

import os
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from rerank import openai_configured, search_moments

# Comma-separated list of allowed frontend origins, set via an env var on
# the host (e.g. "https://your-app.vercel.app"). Defaults to localhost for
# local dev so you don't have to set this while developing.
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]

MAX_QUERY_LENGTH = 300
MAX_BODY_BYTES = 4096
SEARCH_RATE_LIMIT = os.getenv("SEARCH_RATE_LIMIT", "10/minute")
# Hard ceiling on searches per UTC day across all visitors, so a burst of
# traffic (or abuse from many IPs) can't run up the OpenAI bill. 0 disables.
SEARCH_DAILY_LIMIT = int(os.getenv("SEARCH_DAILY_LIMIT", "500"))


def client_ip(request: Request) -> str:
    """Per-IP rate-limit key. Behind a reverse proxy (Render, Azure
    Container Apps) request.client is the proxy, so every visitor would
    share one bucket. Set TRUST_PROXY_HEADERS=true on those hosts to use
    the first X-Forwarded-For address instead. Leave it off when the app
    is reachable directly, because clients can forge that header."""
    if os.getenv("TRUST_PROXY_HEADERS", "").lower() in ("1", "true", "yes"):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return get_remote_address(request)


class DailyCap:
    def __init__(self, limit: int):
        self.limit = limit
        self.day = None
        self.count = 0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        if self.limit <= 0:
            return True
        today = datetime.now(timezone.utc).date()
        with self.lock:
            if self.day != today:
                self.day = today
                self.count = 0
            if self.count >= self.limit:
                return False
            self.count += 1
            return True


daily_cap = DailyCap(SEARCH_DAILY_LIMIT)

limiter = Limiter(key_func=client_ip)

app = FastAPI()
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["POST"],
    allow_headers=["*"],
)

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parents[1] / "data"))
BM25_INDEX_FILE = Path(
    os.getenv("BM25_INDEX_FILE", Path(__file__).resolve().parent / "bm25_index.pkl")
)


@app.middleware("http")
async def limit_body_size(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"error": "Request too large."})
    return await call_next(request)


def _bm25_ready() -> bool:
    return BM25_INDEX_FILE.exists()


@app.get("/health")
def health():
    bm25_ready = _bm25_ready()
    vector_ready = (DATA_DIR / "chroma").exists()
    transcripts_ready = (DATA_DIR / "transcripts").exists()
    ready = bm25_ready and transcripts_ready
    mode = "hybrid" if openai_configured() and vector_ready else "keyword"
    return {
        "status": "ok" if ready else "starting",
        "data_ready": ready,
        "mode": mode,
    }


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=MAX_QUERY_LENGTH)
    date_from: Optional[str] = None  # "YYYY-MM-DD"
    date_to: Optional[str] = None    # "YYYY-MM-DD"

    @field_validator("query")
    @classmethod
    def query_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("query must not be blank")
        return value

    @field_validator("date_from", "date_to")
    @classmethod
    def valid_date(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value == "":
            return None
        try:
            date.fromisoformat(value)
        except ValueError:
            raise ValueError("dates must be YYYY-MM-DD")
        if len(value) != 10:
            raise ValueError("dates must be YYYY-MM-DD")
        return value


@app.post("/search")
@limiter.limit(SEARCH_RATE_LIMIT)
def search_endpoint(request: Request, req: SearchRequest):
    if req.date_from and req.date_to and req.date_from > req.date_to:
        return JSONResponse(
            status_code=422,
            content={"error": "The start date is after the end date."},
        )

    if not _bm25_ready():
        return JSONResponse(
            status_code=503,
            content={"error": "Search data is not available yet."},
        )

    # Only searches that reach the paid pipeline count against the daily cap.
    if openai_configured() and not daily_cap.allow():
        return JSONResponse(
            status_code=429,
            content={"error": "The daily search limit has been reached. Please try again tomorrow."},
            headers={"Retry-After": "3600"},
        )

    results, mode = search_moments(req.query, date_from=req.date_from, date_to=req.date_to)
    return {"results": results, "mode": mode}


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception):
    # Don't leak internal error details (stack traces, file paths) to
    # public callers -- log server-side, return a generic message.
    print(f"Unhandled error: {exc}")
    return JSONResponse(status_code=500, content={"error": "Something went wrong."})
