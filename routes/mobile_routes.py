"""Mobile & Push API — Feature 5 (mobile surface).

A compact, phone-friendly REST surface over data the app already persists,
prepared for the future Android companion app. Additive only: nothing here
writes to chat/session state, and ``core/database.py`` stays untouched.

  GET /api/mobile/bootstrap
      Safe metadata for app start-up: {"user", "is_admin", "version",
      "signup_enabled", "session_count", "default_model", "capabilities"}.
      Never includes secrets (endpoint URLs, headers, keys, tokens).

  GET /api/mobile/sessions?limit=30&archived=false
      Owner-scoped session list (id, name, model, message_count, archived,
      updated_at), newest first; ``limit`` clamped to 1..100.

  GET /api/mobile/session/{session_id}/messages?limit=40
      Owner check via ``_verify_session_owner``; returns the latest ``limit``
      messages (clamped 1..100) in chronological order.

  GET /api/mobile/notifications?limit=30
      Owner-scoped recent NotificationLog rows. The real schema has no
      title/message/created_at columns, so they map from task_name/status,
      body and timestamp respectively.

  GET /api/mobile/projects
      Owner-scoped lightweight project list (id, name, session_count) where
      session_count counts SessionProject links.

Authentication
--------------
Every endpoint accepts BOTH cookie-authenticated browser users and bearer
API tokens. ``effective_user`` resolves bearer ``ody_`` callers back to the
real token owner stamped on ``request.state.api_token_owner`` (see
``src/auth_helpers.effective_user``), so a paired mobile client sees the
SAME owner-scoped data as the owner's desktop UI instead of a separate
"api"-owned silo. Unauthenticated callers get 401 whenever auth is
configured; an empty resolved owner is only possible in explicit
auth-disabled / first-run loopback mode (single-user convention, same as
routes/activity_routes.py), where everything is the local operator's data.
"""

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, text

from core.auth import TOKEN_TTL
from core.database import (
    ChatMessage,
    NotificationLog,
    Project,
    Session as DbSession,
    SessionLocal,
    SessionProject,
    utcnow_naive,
)
from routes.auth_routes import SESSION_COOKIE, _secure_cookie
from src.auth_helpers import (
    effective_user,
    is_delegated_credential,
    require_authenticated_request,
)
from src.constants import APP_VERSION
from src.owner_identity import auth_disabled
from src.rate_limiter import RateLimiter, extract_client_ip

logger = logging.getLogger(__name__)

MAX_LIMIT = 100  # hard clamp for every list endpoint
_mobile_login_limiter = RateLimiter(max_requests=15, window_seconds=60)

_NOTIFICATION_STATE_DDL = text(
    "CREATE TABLE IF NOT EXISTS mobile_notification_state ("
    "owner TEXT PRIMARY KEY, "
    "last_read_at TEXT NOT NULL)"
)
_notif_state_ready = False


def _ensure_notif_state_table(db) -> None:
    global _notif_state_ready
    if _notif_state_ready:
        return
    db.execute(_NOTIFICATION_STATE_DDL)
    db.commit()
    _notif_state_ready = True


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1]
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


class MobileLoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str = ""
    remember: bool = True
    device_label: str = ""


class MobileNotificationsReadRequest(BaseModel):
    through: str = ""


def _clamp_limit(limit: Any, default: int) -> int:
    """Coerce ``limit`` into the 1..MAX_LIMIT range (same as activity routes)."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, MAX_LIMIT))


def _iso(dt: Optional[datetime]) -> Optional[str]:
    """Naive UTC datetimes serialize with an explicit Z suffix, matching
    routes/activity_routes.py and routes/task/task_routes.py."""
    if dt is None:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat() + "Z"
    return str(dt)


def _require_mobile_owner(request: Request) -> str:
    """Resolve the authenticated owner for mobile routes.

    Cookie sessions resolve to the logged-in username; bearer API tokens
    resolve to their token owner via :func:`effective_user`. When no identity
    is attached, the shared gate :func:`require_authenticated_request`
    decides: it raises 401 for unauthenticated cookie callers while auth is
    configured, and returns "" only in explicit auth-disabled / first-run
    loopback mode (single-user convention — empty owner means "everything is
    the local operator's own data").
    """
    owner = effective_user(request)
    if owner:
        return owner
    return require_authenticated_request(request)


def _is_admin(request: Request, owner: str) -> bool:
    """Admin flag for bootstrap metadata.

    Delegated credentials (bearer API tokens) never report admin, mirroring
    ``routes.session_routes._current_user_is_admin``: a token cannot inherit
    the owner's interactive authority.
    """
    if not owner or is_delegated_credential(request):
        return False
    auth_mgr = getattr(request.app.state, "auth_manager", None)
    is_admin = getattr(auth_mgr, "is_admin", None)
    if not callable(is_admin):
        return False
    try:
        return bool(is_admin(owner))
    except Exception:
        logger.debug("is_admin lookup failed for %s", owner, exc_info=True)
        return False


def _signup_enabled(request: Request) -> bool:
    """Safe signup flag from the auth manager (False when unavailable)."""
    auth_mgr = getattr(request.app.state, "auth_manager", None)
    try:
        return bool(getattr(auth_mgr, "signup_enabled", False))
    except Exception:
        return False


def _verify_session_owner(
    request: Request, session_id: str, session_manager=None
) -> Tuple[Optional[str], Optional[str]]:
    """Verify the caller owns ``session_id``; return (owner, incarnation).

    Mirrors ``routes.session_routes._verify_session_owner`` (kept local so
    this lightweight module does not pull the heavy session-route import
    graph): authenticated callers must match the stored DB owner; the
    in-memory ghost fallback covers sessions that exist only in a live
    ``session_manager``; auth-disabled single-user mode verifies existence
    without comparing owners. Raises 401 when unauthenticated with auth on,
    404 when the session is missing or owned by someone else.
    """
    user = effective_user(request)
    if not user and not auth_disabled():
        raise HTTPException(401, "Authentication required")
    db = SessionLocal()
    try:
        row = (
            db.query(DbSession.owner, DbSession.incarnation)
            .filter(DbSession.id == session_id)
            .first()
        )
    finally:
        db.close()
    if row is not None:
        if user and row.owner != user:
            raise HTTPException(404, f"Session {session_id} not found")
        return row.owner, row.incarnation
    # No DB row — allow the caller to read an in-memory ghost they own.
    if session_manager is not None:
        ghost = getattr(session_manager, "sessions", {}).get(session_id)
        if ghost is not None and (not user or getattr(ghost, "owner", None) == user):
            return None, None
    raise HTTPException(404, f"Session {session_id} not found")


def setup_mobile_routes(session_manager=None) -> APIRouter:
    """Build the mobile API router. Nothing is registered at import time.

    ``session_manager`` (optional) is only used for the in-memory ghost
    fallback in session ownership checks, matching
    ``setup_side_thread_routes`` / ``setup_admin_wipe_routes``.
    """
    router = APIRouter(prefix="/api/mobile", tags=["mobile"])

    @router.post("/login")
    async def mobile_login(body: MobileLoginRequest, request: Request, response: Response):
        """Authenticate with username/password (and optional 2FA) for mobile clients.

        Sets the first-party ``SESSION_COOKIE`` so mobile clients using a
        persistent cookie jar (e.g. OkHttp on Android) have full access to
        all existing chat/session/upload/approval/model endpoints.
        """
        if not _mobile_login_limiter.check(extract_client_ip(request)):
            raise HTTPException(429, "Too many requests - try again later")
        auth_mgr = getattr(request.app.state, "auth_manager", None)
        if auth_mgr is None:
            raise HTTPException(503, "Authentication service unavailable")
        username = (body.username or "").strip().lower()
        if not username or not body.password:
            raise HTTPException(400, "Username and password are required")
        generation = auth_mgr.get_user_created_stamp(username)
        if not await asyncio.to_thread(auth_mgr.verify_password, username, body.password) or generation is None:
            raise HTTPException(401, "Invalid credentials")
        if auth_mgr.totp_enabled(username):
            if not body.totp_code:
                return {"ok": False, "requires_totp": True, "username": username}
            if not auth_mgr.totp_verify(username, body.totp_code):
                raise HTTPException(401, "Invalid 2FA code")
        token = await asyncio.to_thread(
            auth_mgr.create_session_trusted, username, expected_generation=generation
        )
        if not token:
            raise HTTPException(401, "Invalid credentials")
        cookie_kwargs = dict(
            key=SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            secure=_secure_cookie(request),
            path="/",
        )
        if body.remember:
            cookie_kwargs["max_age"] = TOKEN_TTL
        response.set_cookie(**cookie_kwargs)

        default_model = ""
        try:
            from src.settings import get_setting

            default_model = str(get_setting("default_model", "") or "")
        except Exception:
            logger.debug("default_model lookup failed", exc_info=True)

        is_admin = False
        privileges = {}
        try:
            is_admin = bool(auth_mgr.is_admin(username))
            privileges = auth_mgr.get_privileges(username) or {}
        except Exception:
            logger.debug("privilege lookup failed for %s", username, exc_info=True)

        return {
            "ok": True,
            "username": username,
            "is_admin": is_admin,
            "privileges": privileges,
            "version": APP_VERSION,
            "default_model": default_model,
            "session_cookie": SESSION_COOKIE,
            "session_ttl": TOKEN_TTL if body.remember else None,
            "capabilities": {
                "projects": True,
                "unified_search": True,
                "side_threads": True,
                "push": False,
                "in_app_notifications": True,
            },
        }

    @router.post("/logout")
    async def mobile_logout(request: Request, response: Response):
        """Revoke the caller's mobile session cookie (idempotent)."""
        auth_mgr = getattr(request.app.state, "auth_manager", None)
        token = request.cookies.get(SESSION_COOKIE)
        if token and auth_mgr is not None:
            auth_mgr.revoke_token(token)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @router.get("/me")
    async def mobile_me(request: Request):
        """Return current authenticated user profile and capabilities."""
        owner = _require_mobile_owner(request)
        auth_mgr = getattr(request.app.state, "auth_manager", None)
        privileges = {}
        if owner and auth_mgr is not None and not is_delegated_credential(request):
            try:
                privileges = auth_mgr.get_privileges(owner) or {}
            except Exception:
                logger.debug("privilege lookup failed for %s", owner, exc_info=True)
        default_model = ""
        try:
            from src.settings import get_setting

            default_model = str(get_setting("default_model", "") or "")
        except Exception:
            logger.debug("default_model lookup failed", exc_info=True)
        return {
            "user": owner,
            "is_admin": _is_admin(request, owner),
            "privileges": privileges,
            "version": APP_VERSION,
            "default_model": default_model,
            "capabilities": {
                "projects": True,
                "unified_search": True,
                "side_threads": True,
                "push": False,
                "in_app_notifications": True,
            },
        }

    @router.get("/bootstrap")
    async def bootstrap(request: Request):
        """Safe start-up metadata for the mobile app. Never secrets."""
        owner = _require_mobile_owner(request)

        db = SessionLocal()
        try:
            q = db.query(func.count(DbSession.id))
            if owner:
                q = q.filter(DbSession.owner == owner)
            session_count = int(q.scalar() or 0)
        finally:
            db.close()

        default_model = ""
        try:
            from src.settings import get_setting

            default_model = str(get_setting("default_model", "") or "")
        except Exception:
            logger.debug("default_model lookup failed", exc_info=True)

        return {
            "user": owner,
            "is_admin": _is_admin(request, owner),
            "version": APP_VERSION,
            "signup_enabled": _signup_enabled(request),
            "session_count": session_count,
            "default_model": default_model,
            "capabilities": {
                "projects": True,
                "unified_search": True,
                "side_threads": True,
                "push": True,
            },
        }

    @router.get("/sessions")
    async def list_sessions(request: Request, limit: int = 30, archived: bool = False):
        """Owner-scoped session list, newest first."""
        owner = _require_mobile_owner(request)
        limit = _clamp_limit(limit, 30)

        db = SessionLocal()
        try:
            q = db.query(
                DbSession.id,
                DbSession.name,
                DbSession.model,
                DbSession.message_count,
                DbSession.archived,
                DbSession.updated_at,
            )
            if archived:
                q = q.filter(DbSession.archived.is_(True))
            else:
                # Legacy rows may carry NULL archived; treat them as not archived.
                q = q.filter(or_(DbSession.archived.is_(None), DbSession.archived.is_(False)))
            if owner:
                q = q.filter(DbSession.owner == owner)
            rows = q.order_by(DbSession.updated_at.desc()).limit(limit).all()
            return {
                "sessions": [
                    {
                        "id": r.id,
                        "name": r.name or "",
                        "model": r.model or "",
                        "message_count": int(r.message_count or 0),
                        "archived": bool(r.archived),
                        "updated_at": _iso(r.updated_at),
                    }
                    for r in rows
                ]
            }
        finally:
            db.close()

    @router.get("/session/{session_id}/messages")
    async def session_messages(request: Request, session_id: str, limit: int = 40):
        """Latest ``limit`` messages of an owned session, chronological order."""
        _verify_session_owner(request, session_id, session_manager)
        limit = _clamp_limit(limit, 40)

        db = SessionLocal()
        try:
            rows = (
                db.query(
                    ChatMessage.id,
                    ChatMessage.role,
                    ChatMessage.content,
                    ChatMessage.timestamp,
                )
                .filter(ChatMessage.session_id == session_id)
                .order_by(ChatMessage.timestamp.desc(), ChatMessage.id.desc())
                .limit(limit)
                .all()
            )
            rows.reverse()  # newest-first query -> chronological payload
            return {
                "session_id": session_id,
                "messages": [
                    {
                        "id": m.id,
                        "role": m.role or "",
                        "content": m.content or "",
                        "timestamp": _iso(m.timestamp),
                    }
                    for m in rows
                ],
            }
        finally:
            db.close()

    @router.get("/notifications")
    async def list_notifications(request: Request, limit: int = 30, since: str = ""):
        """Owner-scoped recent NotificationLog rows with in-app unread state.

        The real schema has no title/message/created_at columns: ``title``
        maps from task_name (falling back to status), ``message`` from body,
        ``created_at`` from timestamp.
        """
        owner = _require_mobile_owner(request)
        limit = _clamp_limit(limit, 30)
        since_dt = _parse_iso_dt(since)

        db = SessionLocal()
        try:
            _ensure_notif_state_table(db)
            state_row = db.execute(
                text(
                    "SELECT last_read_at FROM mobile_notification_state "
                    "WHERE owner = :owner"
                ),
                {"owner": owner},
            ).fetchone()
            last_read_at_str = state_row[0] if state_row else None
            last_read_dt = _parse_iso_dt(last_read_at_str)

            q = db.query(
                NotificationLog.id,
                NotificationLog.task_name,
                NotificationLog.status,
                NotificationLog.body,
                NotificationLog.timestamp,
            )
            if owner:
                q = q.filter(NotificationLog.owner == owner)
            if since_dt is not None:
                q = q.filter(NotificationLog.timestamp > since_dt)
            rows = q.order_by(NotificationLog.timestamp.desc()).limit(limit).all()

            unread_q = db.query(func.count(NotificationLog.id))
            if owner:
                unread_q = unread_q.filter(NotificationLog.owner == owner)
            if last_read_dt is not None:
                unread_q = unread_q.filter(NotificationLog.timestamp > last_read_dt)
            unread_count = int(unread_q.scalar() or 0)

            return {
                "unread_count": unread_count,
                "last_read_at": last_read_at_str,
                "notifications": [
                    {
                        "id": n.id,
                        "title": n.task_name or n.status or "Notification",
                        "message": n.body or "",
                        "status": n.status or "",
                        "created_at": _iso(n.timestamp),
                        "unread": bool(
                            n.timestamp is not None
                            and (last_read_dt is None or n.timestamp > last_read_dt)
                        ),
                    }
                    for n in rows
                ],
            }
        finally:
            db.close()

    @router.post("/notifications/read")
    async def mark_notifications_read(
        request: Request,
        body: Optional[MobileNotificationsReadRequest] = None,
    ):
        """Advance the caller's in-app notification read cursor."""
        owner = _require_mobile_owner(request)
        through_dt = _parse_iso_dt(body.through if body else "") or utcnow_naive()
        through_str = through_dt.isoformat() + "Z"

        db = SessionLocal()
        try:
            _ensure_notif_state_table(db)
            existing = db.execute(
                text(
                    "SELECT owner FROM mobile_notification_state "
                    "WHERE owner = :owner"
                ),
                {"owner": owner},
            ).fetchone()
            if existing is not None:
                db.execute(
                    text(
                        "UPDATE mobile_notification_state "
                        "SET last_read_at = :ts WHERE owner = :owner"
                    ),
                    {"ts": through_str, "owner": owner},
                )
            else:
                db.execute(
                    text(
                        "INSERT INTO mobile_notification_state (owner, last_read_at) "
                        "VALUES (:owner, :ts)"
                    ),
                    {"owner": owner, "ts": through_str},
                )
            db.commit()
            return {"ok": True, "last_read_at": through_str}
        finally:
            db.close()

    @router.get("/projects")
    async def list_projects(request: Request):
        """Owner-scoped lightweight project list with session counts."""
        owner = _require_mobile_owner(request)

        db = SessionLocal()
        try:
            q = db.query(Project.id, Project.name)
            if owner:
                q = q.filter(Project.owner == owner)
            projects = q.order_by(Project.updated_at.desc()).all()
            counts = {}
            if projects:
                ids = [p.id for p in projects]
                count_rows = (
                    db.query(
                        SessionProject.project_id,
                        func.count(SessionProject.session_id),
                    )
                    .filter(SessionProject.project_id.in_(ids))
                    .group_by(SessionProject.project_id)
                    .all()
                )
                counts = {pid: int(cnt) for pid, cnt in count_rows}
            return {
                "projects": [
                    {
                        "id": p.id,
                        "name": p.name or "",
                        "session_count": counts.get(p.id, 0),
                    }
                    for p in projects
                ]
            }
        finally:
            db.close()

    return router