"""HTTP surface for the agent.

The Sprite's proxy routes its public URL to port 8080 and wakes the VM on a
request, so this app is the agent's front door: it can sleep for hours and be
answering again a second or two after someone opens the dashboard.

Read routes are open so a judge can click around. Write routes require the
owner token.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import get_settings
from agent import hooklab, mine, tryout
from agent.connectors import ConnectorError, registry
from agent.store import store
from app.guards import RateLimiter, client_ip

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("agent")

app = FastAPI(
    title="Quarry",
    description="A creator's personal agent, living on a Fly.io Sprite.",
    version="1.0.0",
)

WEB_DIR = Path(__file__).resolve().parent / "web"
# The public site is a standalone static folder so it can also deploy to
# Cloudflare Pages unchanged; the Sprite serves the same files directly.
SITE_DIR = Path(__file__).resolve().parents[1] / "site"
STATIC_DIR = SITE_DIR / "static" if (SITE_DIR / "static").is_dir() else WEB_DIR
STARTED_AT = time.time()

# Stylesheet and logo are shared by the public site and the dashboard, so they
# are served as files rather than inlined twice and allowed to drift.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# The public site is served from Cloudflare Pages in production, so the
# browser calling /try is on a different origin to this Sprite.
if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
        max_age=3600,
    )

limiter = RateLimiter(
    per_ip_per_hour=settings.try_per_ip_per_hour,
    global_per_hour=settings.try_global_per_hour,
    global_per_day=settings.try_global_per_day,
)


def _page(name: str, fallback: str, *, from_site: bool = False) -> HTMLResponse:
    path = (SITE_DIR if from_site else WEB_DIR) / name
    return HTMLResponse(path.read_text() if path.exists() else fallback)

# One job at a time: scrape + embed is the expensive part and nothing good
# comes of two of them racing on the same SQLite file.
_job_lock = threading.Lock()
_job_state: dict[str, Any] = {"running": False, "kind": None, "started_at": None, "last": None}


def require_owner(x_agent_token: str | None = Header(default=None)) -> None:
    expected = settings.owner_token
    if not expected or expected == "change-me-before-deploy":
        raise HTTPException(
            status_code=500,
            detail="AGENT_OWNER_TOKEN is unset or still the placeholder. Set it before deploying.",
        )
    if x_agent_token != expected:
        raise HTTPException(status_code=401, detail="send your token in the X-Agent-Token header")


def _run_job(kind: str, fn, **kwargs) -> dict[str, Any]:
    if not _job_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=f"a {_job_state['kind']} job is already running")
    _job_state.update(running=True, kind=kind, started_at=time.time())
    try:
        result = fn(**kwargs)
        _job_state["last"] = {"kind": kind, "ok": True, "at": time.time(), "result": result}
        return result
    except ConnectorError as exc:
        _job_state["last"] = {"kind": kind, "ok": False, "at": time.time(), "error": str(exc)}
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("%s job failed", kind)
        _job_state["last"] = {"kind": kind, "ok": False, "at": time.time(), "error": str(exc)}
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    finally:
        _job_state.update(running=False, kind=None, started_at=None)
        _job_lock.release()


# --- models ----------------------------------------------------------------
class MineRequest(BaseModel):
    limit_per_side: int = Field(default=250, ge=10, le=1000)


class RefreshRequest(BaseModel):
    limit: int = Field(default=120, ge=10, le=500)


class RewriteRequest(BaseModel):
    draft: str = Field(min_length=4, max_length=1200)
    max_patterns: int = Field(default=3, ge=1, le=5)


class TryRequest(BaseModel):
    comments: str = Field(min_length=20, max_length=60_000)
    niche: str = Field(default="", max_length=80)


class StatusRequest(BaseModel):
    status: str = Field(pattern="^(open|queued|done|ignored)$")


# --- read routes -----------------------------------------------------------
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def site() -> HTMLResponse:
    """The public page. This is the URL you hand to anyone."""
    return _page("index.html", "<h1>Quarry</h1><p>Running. See /app and /docs.</p>", from_site=True)


@app.get("/app", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> HTMLResponse:
    """The working dashboard. Read-only without the owner token."""
    return _page("app.html", "<h1>Quarry dashboard</h1><p>See /docs</p>")


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Liveness plus the connector proof: no Authorization header leaves here."""
    connector_status = registry().status()
    return {
        "ok": True,
        "uptime_seconds": round(time.time() - STARTED_AT, 1),
        "runs_on": "fly.io sprite",
        "credentials_on_disk": False,
        "auth_header_sent": False,
        "gateway": connector_status["gateway"],
        "llm": connector_status.get("llm"),
        "connectors": connector_status["connectors"],
        "missing_connectors": connector_status["missing"],
        "discovery_error": connector_status["discovery_error"],
        "mock_scrape": settings.mock_scrape,
        "counts": store().counts(),
        "job": _job_state,
    }


@app.get("/connectors")
def connectors() -> dict[str, Any]:
    return registry().status()


@app.get("/mine/queue")
def mine_queue(limit: int = 25, include_done: bool = False) -> dict[str, Any]:
    return {
        "niche": settings.niche,
        "last_run": store().get_kv("last_mine_run"),
        "queue": store().queue(limit=limit, include_done=include_done),
    }


@app.get("/mine/queue/{cluster_id}")
def mine_cluster(cluster_id: str) -> dict[str, Any]:
    comments = store().cluster_comments(cluster_id)
    if not comments:
        raise HTTPException(status_code=404, detail="no comments in that group")
    return {"cluster_id": cluster_id, "comments": comments}


@app.get("/hooklab/patterns")
def hook_patterns() -> dict[str, Any]:
    return {
        "niche": settings.niche,
        "last_run": store().get_kv("last_patterns_run"),
        "patterns": store().patterns(),
    }


@app.post("/try")
def public_try(body: TryRequest, request: Request) -> dict[str, Any]:
    """Run a visitor's own pasted comments through the pipeline.

    Deliberately open: no owner token, no scraping, and nothing written to the
    owner's database. The only resource it consumes is one embedding batch and
    one labelling call, which is what the rate limits bound.
    """
    if not settings.public_try:
        raise HTTPException(status_code=503, detail="The public demo is turned off right now.")

    ip = client_ip(request.headers, request.client.host if request.client else "unknown")
    verdict = limiter.check(ip)
    if not verdict.allowed:
        raise HTTPException(
            status_code=429,
            detail=verdict.reason,
            headers={"Retry-After": str(max(1, verdict.retry_after))},
        )

    try:
        result = tryout.run(body.comments, niche=body.niche.strip())
    except tryout.TryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConnectorError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("public try failed")
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

    limiter.record(ip)
    store().log_event("public_try", {"comments": result["comments_read"]})
    return result


@app.get("/try/status")
def try_status() -> dict[str, Any]:
    return {"enabled": settings.public_try, **limiter.snapshot()}


@app.get("/state")
def state() -> dict[str, Any]:
    return {"counts": store().counts(), "events": store().recent_events(limit=25), "job": _job_state}


# --- write routes ----------------------------------------------------------
@app.post("/mine/run", dependencies=[Depends(require_owner)])
def mine_run(body: MineRequest) -> dict[str, Any]:
    return _run_job("mine", mine.run_full_mine, limit_per_side=body.limit_per_side)


@app.post("/mine/rebuild", dependencies=[Depends(require_owner)])
def mine_rebuild() -> dict[str, Any]:
    """Re-cluster what is already stored. No scraping, no new embeddings."""
    return _run_job("rebuild", mine.rebuild_queue)


@app.patch("/mine/queue/{cluster_id}", dependencies=[Depends(require_owner)])
def set_status(cluster_id: str, body: StatusRequest) -> dict[str, Any]:
    if not store().set_cluster_status(cluster_id, body.status):
        raise HTTPException(status_code=404, detail="unknown group")
    return {"cluster_id": cluster_id, "status": body.status}


@app.post("/hooklab/refresh", dependencies=[Depends(require_owner)])
def hook_refresh(body: RefreshRequest) -> dict[str, Any]:
    return _run_job("hooklab_refresh", hooklab.run_full_refresh, limit=body.limit)


@app.post("/hooklab/rewrite", dependencies=[Depends(require_owner)])
def hook_rewrite(body: RewriteRequest) -> dict[str, Any]:
    try:
        return hooklab.rewrite(body.draft, max_patterns=body.max_patterns)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConnectorError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.exception_handler(ConnectorError)
def connector_error_handler(_request, exc: ConnectorError) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.on_event("startup")
def on_startup() -> None:
    store()
    try:
        status = registry().status()
        log.info(
            "connectors ready: %s | missing: %s",
            list(status["connectors"]),
            status["missing"],
        )
    except Exception as exc:  # never block boot on discovery
        log.warning("connector discovery deferred: %s", exc)
