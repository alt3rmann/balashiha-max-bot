import hmac
import logging
import secrets
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from .admin import admin_configured
from .admin import router as admin_router
from .config import settings
from .db import get_session, get_session_factory, init_db
from .services import inbox

logger = logging.getLogger(__name__)

app = FastAPI(title="Balashiha Events Bot", version="0.1.0")

# Signed session cookie for the /admin UI. Without ADMIN_SECRET_KEY a random
# per-process key is used — login sessions just don't survive restarts.
_session_secret = settings.admin_secret_key or secrets.token_hex(32)
if admin_configured() and not settings.admin_secret_key:
    logger.warning(
        "ADMIN_SECRET_KEY is not set — admin sessions will not survive restarts"
    )
app.add_middleware(SessionMiddleware, secret_key=_session_secret, session_cookie="balashiha_admin")
app.include_router(admin_router)
app.mount("/admin/static", StaticFiles(directory=str(Path(__file__).parent / "admin_static")), name="admin-static")

# Header MAX sends on every webhook request when the subscription was
# created with a `secret` (see dev.max.ru docs).
WEBHOOK_SECRET_HEADER = "X-Max-Bot-Api-Secret"


@app.on_event("startup")
async def _startup() -> None:
    await init_db()
    if settings.is_production and not settings.max_webhook_secret:
        logger.critical(
            "MAX_WEBHOOK_SECRET is not configured while ENVIRONMENT=%s — "
            "webhook endpoint is closed (503) until a secret is set",
            settings.environment,
        )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _verify_secret(header_secret: str | None) -> None:
    expected = settings.max_webhook_secret
    if not expected:
        if settings.is_production:
            # Fail closed: no secret configured in production -> reject everything.
            raise HTTPException(status_code=503, detail="webhook secret not configured")
        return  # local dev without secret -> open
    if not header_secret or not hmac.compare_digest(header_secret, expected):
        raise HTTPException(status_code=401, detail="invalid webhook secret")


async def _process_inbox_background(session_factory) -> None:
    """Process newly stored inbox rows outside the request session.
    Failures stay on the row (attempts/last_error) and are retried by the worker."""
    from .bot import MaxApiClient  # lazy to keep import graph simple

    async with session_factory() as session:
        stats = await inbox.process_pending(session, client=MaxApiClient())
    logger.info("inbox background pass: %s", stats)
    if stats["failed"]:
        logger.warning("inbox background pass: %s", stats)


@app.post("/webhook/max")
async def max_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    session_factory=Depends(get_session_factory),
    x_max_bot_api_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    _verify_secret(x_max_bot_api_secret)
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="object payload expected")

    # Falls back to a deterministic fingerprint when MAX sends no explicit id.
    update_id = inbox.extract_update_id(payload)

    # Store first, respond fast. Processing runs in the background and is
    # durable: the inbox row is the source of truth, worker retries failures.
    is_new = await inbox.record_inbox(session, update_id, payload.get("update_type", ""), payload)
    if not is_new:
        return {"status": "duplicate"}

    background_tasks.add_task(_process_inbox_background, session_factory)
    return {"status": "ok"}
