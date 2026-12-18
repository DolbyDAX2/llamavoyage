"""Mobile & Push API — Feature 5 (Web Push subscriptions).

Subscription management for the future Android companion app's Web Push
(VAPID) notifications. Additive only: the ``push_subscriptions`` table is
created lazily with idempotent DDL (same pattern as
``routes/side_thread_routes.py``), so ``core/database.py`` stays untouched.

  GET  /api/push/vapid-key
      {"configured": bool, "public_key": str} from the optional
      VAPID_PUBLIC_KEY env var. The public key is only ever reported when
      present; nothing is fabricated and the private key is never read,
      logged, or returned.

  POST /api/push/subscribe
      Body {"endpoint": str, "keys": {"p256dh", "auth"} | null,
      "device_label": str}. ``endpoint`` must start with https:// (or
      http://localhost / loopback for dev). Upserts on (owner, endpoint).

  POST /api/push/unsubscribe
      Body {"endpoint": str}. Deletes the caller's matching row. Idempotent.

  GET  /api/push/subscriptions
      The caller's subscriptions (id, endpoint, device_label, created_at).
      Raw p256dh/auth key material is NEVER returned in listings.

  POST /api/push/test
      Dry-run status: requires at least one subscription, then returns
      {"ok": true, "queued": N, "vapid_configured": bool}. No push is ever
      actually sent here, so a missing VAPID private key is a clean status
      response, never a crash.

Authentication
--------------
Every endpoint calls ``owner = require_authenticated_request(request)`` and
scopes strictly to that owner: cookie users resolve to their username,
bearer API tokens resolve to their token owner (src.auth_helpers). Rows are
never shared between owners.
"""

import logging
import os
import uuid
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from core.database import SessionLocal, utcnow_naive
from src.auth_helpers import require_authenticated_request

logger = logging.getLogger(__name__)

# Companion table for push subscriptions. Created lazily on first access;
# CREATE TABLE IF NOT EXISTS makes the DDL idempotent. Matches the schema
# contract: id TEXT PK, owner/endpoint TEXT NOT NULL, empty-defaulted key
# material, TEXT created_at, UNIQUE(owner, endpoint).
_PUSH_SUBSCRIPTIONS_DDL = text(
    "CREATE TABLE IF NOT EXISTS push_subscriptions ("
    "id TEXT PRIMARY KEY, "
    "owner TEXT NOT NULL, "
    "endpoint TEXT NOT NULL, "
    "p256dh TEXT DEFAULT '', "
    "auth TEXT DEFAULT '', "
    "device_label TEXT DEFAULT '', "
    "created_at TEXT NOT NULL, "
    "UNIQUE(owner, endpoint))"
)

_ready = False

# Endpoint policy: real Web Push endpoints are https; http is accepted only
# for local development (localhost / loopback).
_ALLOWED_ENDPOINT_PREFIXES = (
    "https://",
    "http://localhost",
    "http://127.0.0.1",
    "http://[::1]",
)

_MAX_ENDPOINT_LEN = 4096
_MAX_LABEL_LEN = 200


class PushSubscribeIn(BaseModel):
    endpoint: str
    keys: Optional[Dict[str, str]] = None
    device_label: str = ""


class PushUnsubscribeIn(BaseModel):
    endpoint: str


def _ensure_table(db) -> None:
    """Create the push_subscriptions table if it is missing (once)."""
    global _ready
    if _ready:
        return
    db.execute(_PUSH_SUBSCRIPTIONS_DDL)
    db.commit()
    _ready = True


def _get_db():
    """Open a DB session, ensuring the companion table exists exactly once."""
    db = SessionLocal()
    try:
        _ensure_table(db)
        return db
    except Exception:
        db.close()
        raise


def _vapid_public_key() -> str:
    return (os.getenv("VAPID_PUBLIC_KEY") or "").strip()


def _vapid_private_key_present() -> bool:
    """Presence check only — the private key is never read further, logged,
    or returned by any endpoint."""
    return bool((os.getenv("VAPID_PRIVATE_KEY") or "").strip())


def _iso_now() -> str:
    return utcnow_naive().isoformat() + "Z"


def _find_subscription(db, owner: str, endpoint: str):
    return db.execute(
        text(
            "SELECT id FROM push_subscriptions "
            "WHERE owner = :owner AND endpoint = :endpoint"
        ),
        {"owner": owner, "endpoint": endpoint},
    ).fetchone()


def setup_push_routes() -> APIRouter:
    """Build the push API router. Nothing is registered at import time."""
    router = APIRouter(prefix="/api/push", tags=["push"])

    @router.get("/vapid-key")
    async def vapid_key(request: Request):
        """Report the configured VAPID public key (or that none is set)."""
        require_authenticated_request(request)
        public_key = _vapid_public_key()
        return {"configured": bool(public_key), "public_key": public_key}

    @router.post("/subscribe")
    async def subscribe(request: Request, body: PushSubscribeIn):
        """Register (or refresh) a push subscription for the caller."""
        owner = require_authenticated_request(request)
        endpoint = (body.endpoint or "").strip()
        if not endpoint:
            raise HTTPException(400, "endpoint is required")
        if len(endpoint) > _MAX_ENDPOINT_LEN:
            raise HTTPException(400, "endpoint too long")
        if not endpoint.startswith(_ALLOWED_ENDPOINT_PREFIXES):
            raise HTTPException(
                400,
                "endpoint must start with https:// "
                "(http://localhost is allowed for development)",
            )

        keys = body.keys if isinstance(body.keys, dict) else {}
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        label = (body.device_label or "").strip()[:_MAX_LABEL_LEN]

        db = _get_db()
        try:
            existing = _find_subscription(db, owner, endpoint)
            if existing is not None:
                db.execute(
                    text(
                        "UPDATE push_subscriptions "
                        "SET p256dh = :p256dh, auth = :auth, device_label = :label "
                        "WHERE id = :id"
                    ),
                    {"p256dh": p256dh, "auth": auth, "label": label, "id": existing[0]},
                )
                db.commit()
                return {"ok": True, "id": existing[0]}

            sub_id = uuid.uuid4().hex
            try:
                db.execute(
                    text(
                        "INSERT INTO push_subscriptions "
                        "(id, owner, endpoint, p256dh, auth, device_label, created_at) "
                        "VALUES (:id, :owner, :endpoint, :p256dh, :auth, :label, :created)"
                    ),
                    {
                        "id": sub_id,
                        "owner": owner,
                        "endpoint": endpoint,
                        "p256dh": p256dh,
                        "auth": auth,
                        "label": label,
                        "created": _iso_now(),
                    },
                )
                db.commit()
            except IntegrityError:
                # Lost a race with a concurrent subscribe for the same
                # (owner, endpoint): fall back to refreshing that row.
                db.rollback()
                row = _find_subscription(db, owner, endpoint)
                if row is None:
                    raise HTTPException(500, "Could not store push subscription")
                db.execute(
                    text(
                        "UPDATE push_subscriptions "
                        "SET p256dh = :p256dh, auth = :auth, device_label = :label "
                        "WHERE id = :id"
                    ),
                    {"p256dh": p256dh, "auth": auth, "label": label, "id": row[0]},
                )
                db.commit()
                return {"ok": True, "id": row[0]}
            return {"ok": True, "id": sub_id}
        finally:
            db.close()

    @router.post("/unsubscribe")
    async def unsubscribe(request: Request, body: PushUnsubscribeIn):
        """Remove the caller's subscription for an endpoint. Idempotent."""
        owner = require_authenticated_request(request)
        endpoint = (body.endpoint or "").strip()

        db = _get_db()
        try:
            db.execute(
                text(
                    "DELETE FROM push_subscriptions "
                    "WHERE owner = :owner AND endpoint = :endpoint"
                ),
                {"owner": owner, "endpoint": endpoint},
            )
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    @router.get("/subscriptions")
    async def list_subscriptions(request: Request):
        """List the caller's subscriptions. Raw key material is never exposed."""
        owner = require_authenticated_request(request)

        db = _get_db()
        try:
            rows = db.execute(
                text(
                    "SELECT id, endpoint, device_label, created_at "
                    "FROM push_subscriptions WHERE owner = :owner "
                    "ORDER BY created_at DESC"
                ),
                {"owner": owner},
            ).fetchall()
            return {
                "subscriptions": [
                    {
                        "id": r[0],
                        "endpoint": r[1],
                        "device_label": r[2] or "",
                        "created_at": r[3],
                    }
                    for r in rows
                ]
            }
        finally:
            db.close()

    @router.post("/test")
    async def test_push(request: Request):
        """Dry-run push status. Never sends anything, never crashes on a
        missing VAPID private key."""
        owner = require_authenticated_request(request)

        db = _get_db()
        try:
            count = db.execute(
                text("SELECT COUNT(*) FROM push_subscriptions WHERE owner = :owner"),
                {"owner": owner},
            ).scalar()
        finally:
            db.close()

        queued = int(count or 0)
        if queued == 0:
            raise HTTPException(
                400, "No push subscriptions registered for this account"
            )
        return {
            "ok": True,
            "queued": queued,
            "vapid_configured": bool(_vapid_public_key() and _vapid_private_key_present()),
        }

    return router