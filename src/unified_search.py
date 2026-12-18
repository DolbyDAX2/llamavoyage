"""Owner-scoped unified search across chats, notes, documents, and projects.

Every query is filtered strictly by the authenticated owner and uses
parameterized SQLAlchemy text/ORM statements with case-insensitive LIKE.
``%`` / ``_`` in the user query are escaped so they can't act as wildcards.
"""
import logging
from typing import Optional

from sqlalchemy import or_, text
from sqlalchemy.exc import SQLAlchemyError

from core.database import SessionLocal, Session, ChatMessage, Note, Document, Project

logger = logging.getLogger(__name__)

_ALLOWED_TYPES = ("chats", "notes", "documents", "projects")
_MAX_LIMIT = 25
_SNIPPET_WIDTH = 160
_LIKE_ESCAPE = "\\"


def _clamp_limit(limit) -> int:
    """Coerce ``limit`` to an int in [1, 25]; anything unusable falls back to 10."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 10
    return max(1, min(_MAX_LIMIT, limit))


def _like_pattern(q: str) -> str:
    """Wrap ``q`` in %...% with LIKE metacharacters escaped (backslash escape)."""
    escaped = (
        q.replace(_LIKE_ESCAPE, _LIKE_ESCAPE + _LIKE_ESCAPE)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )
    return f"%{escaped}%"


def _snippet(content: Optional[str], q: str, width: int = _SNIPPET_WIDTH) -> str:
    """Short whitespace-flattened excerpt centered on the first match of ``q``."""
    if not content:
        return ""
    flat = " ".join(str(content).split())
    idx = flat.lower().find(q.lower())
    if idx < 0:
        return flat[:width]
    start = max(0, idx - width // 3)
    return flat[start:start + width].strip()


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _empty_results() -> dict:
    return {name: [] for name in _ALLOWED_TYPES}


def _search_chats(db, owner: str, pattern: str, q: str, limit: int) -> list:
    """Session-name hits first, then matching message content (owner-scoped)."""
    out = []
    sessions = (
        db.query(Session)
        .filter(Session.owner == owner, Session.name.ilike(pattern, escape=_LIKE_ESCAPE))
        .order_by(Session.updated_at.desc())
        .limit(limit)
        .all()
    )
    for s in sessions:
        out.append(
            {
                "type": "chat",
                "id": s.id,
                "title": s.name or "Untitled chat",
                "snippet": _snippet(s.name, q),
                "updated_at": _iso(s.updated_at),
                "session_id": s.id,
            }
        )
    if len(out) < limit:
        rows = (
            db.query(ChatMessage, Session)
            .join(Session, Session.id == ChatMessage.session_id)
            .filter(
                Session.owner == owner,
                ChatMessage.content.ilike(pattern, escape=_LIKE_ESCAPE),
            )
            .order_by(ChatMessage.timestamp.desc())
            .limit(limit - len(out))
            .all()
        )
        for msg, s in rows:
            out.append(
                {
                    "type": "chat",
                    "id": msg.id,
                    "title": s.name or "Untitled chat",
                    "snippet": _snippet(msg.content, q),
                    "updated_at": _iso(msg.timestamp),
                    "session_id": s.id,
                }
            )
    return out


def _search_notes(db, owner: str, pattern: str, q: str, limit: int) -> list:
    rows = (
        db.query(Note)
        .filter(
            Note.owner == owner,
            or_(
                Note.title.ilike(pattern, escape=_LIKE_ESCAPE),
                Note.content.ilike(pattern, escape=_LIKE_ESCAPE),
            ),
        )
        .order_by(Note.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "type": "note",
            "id": n.id,
            "title": n.title or "Untitled note",
            "snippet": _snippet(n.content or n.title, q),
            "updated_at": _iso(n.updated_at),
        }
        for n in rows
    ]


def _search_documents(db, owner: str, pattern: str, q: str, limit: int) -> list:
    rows = (
        db.query(Document)
        .filter(
            Document.owner == owner,
            or_(
                Document.title.ilike(pattern, escape=_LIKE_ESCAPE),
                Document.current_content.ilike(pattern, escape=_LIKE_ESCAPE),
            ),
        )
        .order_by(Document.updated_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "type": "document",
            "id": d.id,
            "title": d.title or "Untitled document",
            "snippet": _snippet(d.current_content, q),
            "updated_at": _iso(d.updated_at),
        }
        for d in rows
    ]


def _search_projects(db, owner: str, pattern: str, q: str, limit: int) -> list:
    """Match project name plus the lazily-created profile fields.

    If ``project_profiles`` doesn't exist yet (no project route has run),
    fall back to a name-only ORM query instead of failing the whole search.
    """
    try:
        rows = db.execute(
            text(
                "SELECT p.id AS id, p.name AS name, "
                "COALESCE(pr.description, '') AS description, "
                "COALESCE(pr.instructions, '') AS instructions, "
                "p.updated_at AS updated_at "
                "FROM projects p "
                "LEFT JOIN project_profiles pr ON pr.project_id = p.id "
                "WHERE p.owner = :owner AND ("
                "p.name LIKE :pat ESCAPE '\\' "
                "OR COALESCE(pr.description, '') LIKE :pat ESCAPE '\\' "
                "OR COALESCE(pr.instructions, '') LIKE :pat ESCAPE '\\' "
                ") ORDER BY p.updated_at DESC LIMIT :lim"
            ),
            {"owner": owner, "pat": pattern, "lim": limit},
        ).fetchall()
    except SQLAlchemyError:
        logger.debug("project_profiles not available; falling back to name-only search")
        rows = []
        projects = (
            db.query(Project)
            .filter(Project.owner == owner, Project.name.ilike(pattern, escape=_LIKE_ESCAPE))
            .order_by(Project.updated_at.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "type": "project",
                "id": p.id,
                "title": p.name or "Untitled project",
                "snippet": _snippet(p.name, q),
                "updated_at": _iso(p.updated_at),
            }
            for p in projects
        ]

    out = []
    q_lower = q.lower()
    for row in rows:
        snippet_src = row.name or ""
        if q_lower not in snippet_src.lower():
            for candidate in (row.description, row.instructions):
                if candidate and q_lower in candidate.lower():
                    snippet_src = candidate
                    break
        out.append(
            {
                "type": "project",
                "id": row.id,
                "title": row.name or "Untitled project",
                "snippet": _snippet(snippet_src, q),
                "updated_at": _iso(row.updated_at),
            }
        )
    return out


def search(owner: str, q: str, types: list[str] | None = None, limit: int = 10) -> dict:
    """Search the owner's chats, notes, documents, and projects.

    Args:
        owner: authenticated username; every query is filtered by it.
        q: raw query string (stripped; empty query returns no results).
        types: optional subset of {"chats", "notes", "documents", "projects"};
            None/empty (or nothing valid) searches all four.
        limit: per-type result cap, clamped to [1, 25].

    Returns:
        ``{"query": q, "results": {...four lists...}, "total": N}`` where each
        item is ``{"type", "id", "title", "snippet", "updated_at"}`` (chats
        also carry ``"session_id"``).
    """
    q = (q or "").strip()
    limit = _clamp_limit(limit)
    if not q:
        return {"query": "", "results": _empty_results(), "total": 0}

    requested = [str(t).strip().lower() for t in (types or []) if str(t).strip()]
    active = [t for t in requested if t in _ALLOWED_TYPES]
    if not active:
        active = list(_ALLOWED_TYPES)

    pattern = _like_pattern(q)
    results = _empty_results()

    db = SessionLocal()
    try:
        if "chats" in active:
            results["chats"] = _search_chats(db, owner, pattern, q, limit)
        if "notes" in active:
            results["notes"] = _search_notes(db, owner, pattern, q, limit)
        if "documents" in active:
            results["documents"] = _search_documents(db, owner, pattern, q, limit)
        if "projects" in active:
            results["projects"] = _search_projects(db, owner, pattern, q, limit)
    finally:
        db.close()

    total = sum(len(items) for items in results.values())
    return {"query": q, "results": results, "total": total}