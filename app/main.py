"""Web server: receives Front AI agent webhooks and processes them one at a time."""
from __future__ import annotations

import json
import logging
import queue
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request

from .config import get_settings
from .front import Event, FrontMCP, TokenProvider, timestamp_is_fresh, verify_signature
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("agent")

settings = get_settings()
jobs: "queue.Queue[Event]" = queue.Queue()
_agent = None


def get_agent():
    global _agent
    if _agent is None:
        import anthropic

        from .workflow import Agent

        front = FrontMCP(settings.front_mcp_url, TokenProvider(
            settings.front_oauth_url, settings.front_client_id, settings.front_client_secret))
        _agent = Agent(settings, front, anthropic.Anthropic(api_key=settings.anthropic_api_key),
                       Store(settings.data_dir))
    return _agent


def worker() -> None:
    # One job at a time keeps Veroot and Front rate limits simple.
    while True:
        event = jobs.get()
        try:
            get_agent().handle(event)
        except Exception:
            log.exception("job failed: %s", event)
        finally:
            jobs.task_done()


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=worker, daemon=True).start()
    log.info("worker started (dry_run=%s, require_approval=%s)", settings.dry_run, settings.require_approval)
    yield


app = FastAPI(title="Trident Veroot onboarding agent", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"ok": True, "queued": jobs.qsize(), "dry_run": settings.dry_run}


@app.post("/webhook")
async def webhook(request: Request) -> dict:
    raw = await request.body()
    headers = dict(request.headers)
    if not verify_signature(settings.front_signing_secret, raw, headers) or not timestamp_is_fresh(headers):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        event = Event.parse(json.loads(raw or b"{}"))
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    jobs.put(event)  # acknowledge now, work afterwards (Front retries slow responses)
    return {"ok": True}
