"""Owner-scoped unified search across files, chats, notes, documents, and projects.

Every query is filtered strictly by the authenticated owner and uses
parameterized SQLAlchemy text/ORM statements with case-insensitive LIKE.
``%`` / ``_`` in the user query are escaped so they can't act as wildcards.

Each result row carries the context the UI needs to explain *why* it
matched:

- ``snippet``     — whitespace-collapsed excerpt centered on the match
- ``match_kind``  — ``title`` / ``message`` / ``file`` for chats, ``file``
                    for files, ``title`` / ``content`` for notes, documents,
                    projects
- ``match_count`` — chats only: distinct matching messages inside the
                    session (chat rows are deduplicated to one per session)
- ``message_id``  — chats/files: the exact message the UI should jump to
                    (chats report the newest matching message, or ``None``
                    for title-only matches)
"""
import json
import logging
import re
from typing import Optional

from sqlalchemy import or_, text
from sqlalchemy.exc import SQLAlchemyError

from core.database import SessionLocal, Session, ChatMessage, Note, Document, Project

logger = logging.getLogger(__name__)

_ALLOWED_TYPES = ("files", "chats", "notes", "documents", "projects")
_MAX_LIMIT = 25
_LIKE_ESCAPE = "\\"
_SNIPPET_RADIUS = 55
# Cap on matching messages scanned per chat search before grouping. Rows
# arrive newest-first, so only very old matches in busy sessions can be missed.
_MAX_MESSAGE_SCAN = 400

# Message-content lines that reference an attachment / uploaded file, e.g.
# "[Image attached: report.png]", "[Attached document: x — ...]",
# "[PDF attached: ...]", markdown images, or file:// URIs.
_ATTACHMENT_LINE_RE = re.compile(
    r"^\s*(?:\[[^\]\n]*attach[^\]\n]*\]"
    r"|!\[[^\]\n]*\]\([^)\n]*\)"
    r"|file://\S+)",
    re.IGNORECASE,
)
# A bare filename token with an alphabetic extension (report.pdf, notes.md).
# Letters-only extensions keep versions like "v1.2" from reading as files.
_FILE_TOKEN_RE = re.compile(r"[^\s\"'`<>()\[\]{},;]+\.[A-Za-z]{1,8}\b")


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


def _make_snippet(text: str, query: str, radius: int = _SNIPPET_RADIUS) -> str:
    """Whitespace-collapsed excerpt of ``text`` centered on the match of ``query``.

    The match is located case-insensitively; the excerpt spans up to
    ``radius`` characters on each side and is prefixed/suffixed with ``…``
    when it was truncated. Falls back to the first ``radius * 2`` characters
    when ``query`` does not appear in ``text``.
    """
    if not text:
        return ""
    flat = " ".join(str(text).split())
    q = (query or "").lower()
    idx = flat.lower().find(q) if q else -1
    if idx < 0:
        if len(flat) <= radius * 2:
            return flat
        return flat[: radius * 2].rstrip() + "…"
    start = max(0, idx - radius)
    end = min(len(flat), idx + len(query) + radius)
    excerpt = flat[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + excerpt + suffix


def _classify_message_hit(content: Optional[str], q: str) -> str:
    """``"file"`` when the match sits on an attachment/file reference.

    Heuristic, in order: a line containing ``q`` that looks like an
    attachment reference (``[Image attached: ...]``, ``[Attached document:
    ...]``, markdown image, ``file://`` URI), or a filename-like token with
    an alphabetic extension that contains ``q`` (``report.pdf``). Otherwise
    the hit is plain ``"message"`` content.
    """
    q_lower = (q or "").lower()
    if not q_lower or not content:
        return "message"
    body = str(content)
    for line in body.splitlines():
        if q_lower in line.lower() and _ATTACHMENT_LINE_RE.search(line):
            return "file"
    for token in _FILE_TOKEN_RE.findall(body):
        if q_lower in token.lower():
            return "file"
    return "message"


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _empty_results() -> dict:
    return {name: [] for name in _ALLOWED_TYPES}


def _search_files(db, owner: str, pattern: str, q: str, limit: int) -> list:
    """Files attached to the owner's chat messages, matched by attachment name.

    Scans ``chat_messages.metadata`` (JSON text) of the owner's sessions for
    an ``attachments`` list and reports every attachment whose ``name``
    contains ``q`` (case-insensitive) — even when the message content itself
    is just a placeholder like ``"[Attached non-text file]"``. Rows arrive
    newest-first (message timestamp) and are deduplicated by
    ``(session_id, message_id, filename)``. The ``Session.owner`` filter
    guarantees another user's files never leak into these results.
    """
    rows = (
        db.query(ChatMessage, Session)
        .join(Session, Session.id == ChatMessage.session_id)
        .filter(
            Session.owner == owner,
            ChatMessage.meta_data.ilike(pattern, escape=_LIKE_ESCAPE),
        )
        .order_by(ChatMessage.timestamp.desc())
        .all()
    )

    q_lower = q.lower()
    out = []
    seen = set()
    for msg, sess in rows:
        if len(out) >= limit:
            break
        try:
            meta = json.loads(msg.meta_data) if msg.meta_data else None
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        attachments = meta.get("attachments")
        if not isinstance(attachments, list):
            continue
        sess_name = sess.name or "Untitled chat"
        for att in attachments:
            if not isinstance(att, dict):
                continue
            name = att.get("name")
            if not name or q_lower not in str(name).lower():
                continue
            name = str(name)
            key = (msg.session_id, msg.id, name.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "type": "file",
                    "id": str(att.get("id") or f"{msg.id}:{name}"),
                    "title": name,
                    "session_id": msg.session_id,
                    "session_title": sess_name,
                    "message_id": msg.id,
                    "mime": str(att.get("mime") or ""),
                    "snippet": f"Attached in: {sess_name}",
                    "match_kind": "file",
                    "updated_at": _iso(msg.timestamp),
                }
            )
            if len(out) >= limit:
                break
    return out


def _search_chats(db, owner: str, pattern: str, q: str, limit: int) -> list:
    """One row per matching session; session-name hits ordered first.

    A session matching both by name and by message content appears exactly
    once: the title snippet is kept when ``q`` occurs in the session name,
    otherwise the snippet of the *latest* matching message wins so it agrees
    with ``message_id`` — the newest matching message the UI jumps to.
    ``match_count`` counts the distinct matching messages of the session;
    ``match_kind`` still upgrades a plain ``message`` hit to ``file`` when
    any matching message carries an attachment/file reference.
    """
    q_lower = q.lower()

    sessions_by_name = (
        db.query(Session)
        .filter(Session.owner == owner, Session.name.ilike(pattern, escape=_LIKE_ESCAPE))
        .order_by(Session.updated_at.desc())
        .limit(limit)
        .all()
    )
    message_rows = (
        db.query(ChatMessage, Session)
        .join(Session, Session.id == ChatMessage.session_id)
        .filter(
            Session.owner == owner,
            ChatMessage.content.ilike(pattern, escape=_LIKE_ESCAPE),
        )
        .order_by(ChatMessage.timestamp.desc())
        .limit(_MAX_MESSAGE_SCAN)
        .all()
    )

    # session_id -> aggregation state. Insertion order drives the final
    # ordering: name-hit sessions first (newest updated_at), then
    # message-only sessions (newest matching message first).
    agg: dict = {}
    for s in sessions_by_name:
        agg[s.id] = {
            "session": s,
            "kind": "title",
            "snippet": _make_snippet(s.name or "", q),
            "messages": 0,
            "best_kind": None,
            "latest_msg_id": None,
            "latest_snippet": "",
        }

    for msg, s in message_rows:
        rec = agg.get(s.id)
        if rec is None:
            rec = {
                "session": s,
                "kind": "message",
                "snippet": "",
                "messages": 0,
                "best_kind": None,
                "latest_msg_id": None,
                "latest_snippet": "",
            }
            agg[s.id] = rec
        rec["messages"] += 1
        kind = _classify_message_hit(msg.content, q)
        # Rows are newest-first: the first matching message of a session is
        # its latest one — remember it so the snippet and ``message_id``
        # always point at the same (jumpable) message.
        if rec["latest_msg_id"] is None:
            rec["latest_msg_id"] = msg.id
            rec["latest_snippet"] = _make_snippet(msg.content, q)
        # Upgrade the reported kind to a "file" hit when one exists — it
        # explains why the session matched most precisely.
        if rec["best_kind"] is None or (kind == "file" and rec["best_kind"] != "file"):
            rec["best_kind"] = kind

    out = []
    for rec in agg.values():
        s = rec["session"]
        message_id = rec["latest_msg_id"]
        if rec["kind"] == "title":
            kind, snippet = "title", rec["snippet"]
            # Title plus message hits: show/jump to the latest matching
            # message when the query isn't actually part of the session name.
            if rec["messages"] and q_lower not in (s.name or "").lower():
                kind, snippet = rec["best_kind"], rec["latest_snippet"]
        else:
            # Message-only session: snippet/jump target come from the latest
            # matching message; the kind keeps the file-upgrade signal.
            kind, snippet = rec["best_kind"], rec["latest_snippet"]
        out.append(
            {
                "type": "chat",
                "id": s.id,
                "session_id": s.id,
                "title": s.name or "Untitled chat",
                "snippet": snippet,
                "message_id": message_id,
                "match_kind": kind,
                "match_count": rec["messages"],
                "updated_at": _iso(s.updated_at),
            }
        )
        if len(out) >= limit:
            break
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
    q_lower = q.lower()
    out = []
    for n in rows:
        title = n.title or ""
        if q_lower and q_lower in title.lower():
            kind, snippet = "title", _make_snippet(title, q)
        else:
            kind = "content"
            snippet = _make_snippet(n.content or title, q)
        out.append(
            {
                "type": "note",
                "id": n.id,
                "title": n.title or "Untitled note",
                "snippet": snippet,
                "match_kind": kind,
                "updated_at": _iso(n.updated_at),
            }
        )
    return out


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
    q_lower = q.lower()
    out = []
    for d in rows:
        title = d.title or ""
        if q_lower and q_lower in title.lower():
            kind, snippet = "title", _make_snippet(title, q)
        else:
            kind = "content"
            snippet = _make_snippet(d.current_content, q)
        out.append(
            {
                "type": "document",
                "id": d.id,
                "title": d.title or "Untitled document",
                "snippet": snippet,
                "match_kind": kind,
                "updated_at": _iso(d.updated_at),
            }
        )
    return out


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
                "snippet": _make_snippet(p.name, q),
                "match_kind": "title",
                "updated_at": _iso(p.updated_at),
            }
            for p in projects
        ]

    out = []
    q_lower = q.lower()
    for row in rows:
        name = row.name or ""
        if q_lower in name.lower():
            kind, snippet_src = "title", name
        else:
            kind = "content"
            snippet_src = name
            for candidate in (row.description, row.instructions):
                if candidate and q_lower in candidate.lower():
                    snippet_src = candidate
                    break
        out.append(
            {
                "type": "project",
                "id": row.id,
                "title": row.name or "Untitled project",
                "snippet": _make_snippet(snippet_src, q),
                "match_kind": kind,
                "updated_at": _iso(row.updated_at),
            }
        )
    return out


def search(owner: str, q: str, types: list[str] | None = None, limit: int = 10) -> dict:
    """Search the owner's files, chats, notes, documents, and projects.

    Args:
        owner: authenticated username; every query is filtered by it.
        q: raw query string (stripped; empty query returns no results).
        types: optional subset of {"files", "chats", "notes", "documents",
            "projects"}; None/empty (or nothing valid) searches all five.
        limit: per-type result cap, clamped to [1, 25].

    Returns:
        ``{"query": q, "results": {...five lists...}, "total": N}``. Each
        item carries ``{"type", "id", "title", "snippet", "match_kind",
        "updated_at"}``; chat items additionally carry ``"session_id"``,
        ``"match_count"`` (distinct matching messages in that session —
        chat rows are deduplicated to one row per session) and
        ``"message_id"`` (newest matching message, or None for title-only
        matches); file items additionally carry ``"session_id"``,
        ``"session_title"`` and ``"message_id"`` (the attachment's message).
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
        if "files" in active:
            results["files"] = _search_files(db, owner, pattern, q, limit)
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