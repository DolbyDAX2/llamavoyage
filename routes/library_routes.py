"""Unified Library API — one owner-scoped browse surface across every
content kind the account owns.

Endpoints (all strictly owner-isolated):

    GET    /api/library?kind=&q=&archived=&limit=
        → {"items": [{"kind", "id", "title", "subtitle", "archived",
                      "updated_at", "meta"}, ...],
           "counts": {"chat": N, "document": N, "note": N,
                      "image": N, "project": N}}
        ``kind`` is one of all|chat|document|note|image|project.
        ``q`` is a case-insensitive substring match on the displayed title.
        ``archived`` filters by the archived state where the kind has such
        a column (chat/document/note); kinds without one (image/project)
        are included when archived=false and excluded when archived=true.
        Items sort newest ``updated_at`` first, capped at ``limit`` (1–100).

    POST   /api/library/archive
        body {"kind": "chat", "id": str, "archived": bool}
        Toggles ``Session.archived`` (owner-checked, 404 when the row is
        missing or owned by someone else). Other kinds answer a graceful
        400 — they have no archive lifecycle in the Library.

    DELETE /api/library/{kind}/{item_id}
        Deletes a chat, document, note, or project (owner-checked).
        Deleting a project removes its ``project_profiles`` row and
        ``session_projects`` bindings WITHOUT deleting the linked sessions;
        deleting a chat detaches its documents (they survive as library
        orphans) and removes its messages/bindings.

Additive module: the app mounts it with
``app.include_router(setup_library_routes(session_manager))``.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import inspect, or_, text

from core.database import (
    ChatMessage,
    Document,
    GalleryImage,
    Note,
    NoteShare,
    Project,
    ProjectMember,
    Session as DbSession,
    SessionLocal,
    SessionProject,
    utcnow_naive,
)
from core.note_versions import delete_note_versions
from src.auth_helpers import owner_filter, require_authenticated_request
from src.session_search import escape_like_pattern

logger = logging.getLogger(__name__)

KINDS = ("chat", "document", "note", "image", "project")
DELETABLE_KINDS = ("chat", "document", "note", "project")
LIMIT_MIN = 1
LIMIT_MAX = 100
_SNIPPET_LEN = 110
_EPOCH = datetime.min


# ── Small helpers ──


def _owned_query(db, model, owner: str):
    """Owner-scoped query: strict ``owner == owner`` when an owner is
    resolved; a no-op only in single-user / auth-disabled mode (where
    ``require_authenticated_request`` yields "")."""
    return owner_filter(db.query(model), model, owner, include_shared=False)


def _owned_row(db, model, row_id: str, owner: str):
    row = _owned_query(db, model, owner).filter(model.id == row_id).first()
    if row is None:
        raise HTTPException(404, "Item not found")
    return row


def _like_pattern(q: str) -> str:
    return "%" + escape_like_pattern((q or "").strip()) + "%"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _snippet(value: Optional[str], max_len: int = _SNIPPET_LEN) -> str:
    flat = " ".join(str(value or "").split())
    return flat[:max_len]


def _clamp_limit(limit: int) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    return max(LIMIT_MIN, min(LIMIT_MAX, limit))


def _title_clause(model, pattern: str):
    """Case-insensitive substring match on the displayed title surface.
    Gallery has no single title column, so caption/prompt/filename all
    count as its title."""
    if model is GalleryImage:
        return or_(
            GalleryImage.caption.ilike(pattern, escape="\\"),
            GalleryImage.prompt.ilike(pattern, escape="\\"),
            GalleryImage.filename.ilike(pattern, escape="\\"),
        )
    column = model.name if model in (DbSession, Project) else model.title
    return column.ilike(pattern, escape="\\")


def _kind_query(db, model, owner: str, pattern: str, has_query: bool,
                archived: bool):
    """Owner + q (+ archived) filtered query for one kind. Kinds without an
    ``archived`` column match everything when archived=false and nothing
    when archived=true."""
    query = _owned_query(db, model, owner)
    if has_query:
        query = query.filter(_title_clause(model, pattern))
    if hasattr(model, "archived"):
        if archived:
            query = query.filter(model.archived.is_(True))
        else:
            # Legacy NULL rows count as not-archived.
            query = query.filter(
                or_(model.archived.is_(None), model.archived.is_(False))
            )
    elif archived:
        return query.filter(model.id.is_(None))  # matches nothing
    return query


# ── Per-kind item builders ──


def _chat_items(rows: List[DbSession]) -> List[Dict[str, Any]]:
    items = []
    for s in rows:
        bits = [s.model or ""]
        if s.message_count:
            bits.append(f"{s.message_count} messages")
        items.append({
            "kind": "chat",
            "id": s.id,
            "title": s.name or "(untitled chat)",
            "subtitle": " · ".join(b for b in bits if b),
            "archived": bool(s.archived),
            "updated_at": _iso(s.updated_at),
            "_sort_dt": s.updated_at or _EPOCH,
            "meta": {
                "model": s.model,
                "mode": s.mode,
                "message_count": s.message_count or 0,
                "folder": s.folder,
                "is_incognito": bool(getattr(s, "is_incognito", False)),
                "last_message_at": _iso(getattr(s, "last_message_at", None)),
            },
        })
    return items


def _document_items(rows: List[Document]) -> List[Dict[str, Any]]:
    items = []
    for d in rows:
        items.append({
            "kind": "document",
            "id": d.id,
            "title": d.title or "Untitled document",
            "subtitle": _snippet(d.current_content),
            "archived": bool(d.archived),
            "updated_at": _iso(d.updated_at),
            "_sort_dt": d.updated_at or _EPOCH,
            "meta": {
                "language": d.language,
                "version_count": d.version_count or 1,
                "session_id": d.session_id,
                "tidy_verdict": d.tidy_verdict,
            },
        })
    return items


def _note_items(rows: List[Note]) -> List[Dict[str, Any]]:
    items = []
    for n in rows:
        subtitle = _snippet(n.content)
        if not subtitle and n.label:
            subtitle = n.label
        items.append({
            "kind": "note",
            "id": n.id,
            "title": n.title or "(untitled note)",
            "subtitle": subtitle,
            "archived": bool(n.archived),
            "updated_at": _iso(n.updated_at),
            "_sort_dt": n.updated_at or _EPOCH,
            "meta": {
                "note_type": n.note_type or "note",
                "pinned": bool(n.pinned),
                "label": n.label,
                "color": n.color,
            },
        })
    return items


def _image_items(rows: List[GalleryImage]) -> List[Dict[str, Any]]:
    items = []
    for img in rows:
        title = (img.caption or "").strip()
        if not title:
            title = _snippet(img.prompt, 60)
        if not title:
            title = img.filename
        subtitle_bits = [img.model or "", img.size or ""]
        items.append({
            "kind": "image",
            "id": img.id,
            "title": title or "(image)",
            "subtitle": " · ".join(b for b in subtitle_bits if b),
            "archived": False,  # gallery rows carry no archived column
            "updated_at": _iso(img.updated_at),
            "_sort_dt": img.updated_at or _EPOCH,
            "meta": {
                "filename": img.filename,
                "model": img.model,
                "size": img.size,
                "favorite": bool(img.favorite),
                "width": img.width,
                "height": img.height,
                "album_id": img.album_id,
                "taken_at": _iso(img.taken_at),
            },
        })
    return items


def _project_items(rows: List[Project],
                   descriptions: Dict[str, str]) -> List[Dict[str, Any]]:
    items = []
    for p in rows:
        items.append({
            "kind": "project",
            "id": p.id,
            "title": p.name or "(untitled project)",
            "subtitle": _snippet(descriptions.get(p.id, "")),
            "archived": False,  # projects carry no archived column
            "updated_at": _iso(p.updated_at),
            "_sort_dt": p.updated_at or _EPOCH,
            "meta": {
                "revision": p.revision or 1,
                "created_at": _iso(p.created_at),
            },
        })
    return items


def _project_descriptions(db) -> Dict[str, str]:
    """description map from the lazily-created project_profiles companion
    table. Returns {} when the table does not exist yet (first run)."""
    try:
        if not inspect(db.get_bind()).has_table("project_profiles"):
            return {}
        rows = db.execute(
            text("SELECT project_id, description FROM project_profiles")
        ).all()
        return {str(r[0]): (r[1] or "") for r in rows}
    except Exception:
        logger.debug("project_profiles subtitle lookup skipped", exc_info=True)
        return {}


# ── Deletion helpers ──


def _delete_chat(db, sid: str, owner: str, session_manager) -> None:
    """Owner-checked chat delete. Prefers SessionManager (it also cleans
    up messages, images, bindings and in-memory state); falls back to a
    manual equivalent when no manager is wired."""
    _owned_row(db, DbSession, sid, owner)
    if session_manager is not None:
        if not session_manager.delete_session(sid):
            raise HTTPException(404, "Chat not found")
        return
    # Fallback mirrors SessionManager.delete_session's DB work: documents
    # detach (SET NULL semantics), messages and bindings go with the chat.
    db.query(Document).filter(Document.session_id == sid).update(
        {Document.session_id: None}, synchronize_session=False
    )
    db.query(ChatMessage).filter(ChatMessage.session_id == sid).delete(
        synchronize_session=False
    )
    db.query(SessionProject).filter(SessionProject.session_id == sid).delete(
        synchronize_session=False
    )
    row = db.query(DbSession).filter(DbSession.id == sid).first()
    if row is not None:
        db.delete(row)


def _delete_document(db, doc_id: str, owner: str) -> None:
    row = _owned_row(db, Document, doc_id, owner)
    # DocumentVersion rows cascade via the ORM relationship.
    db.delete(row)


def _delete_note(db, note_id: str, owner: str) -> None:
    row = _owned_row(db, Note, note_id, owner)
    delete_note_versions(db, [row.id])
    db.query(NoteShare).filter(NoteShare.note_id == row.id).delete(
        synchronize_session=False
    )
    db.delete(row)


def _delete_project(db, project_id: str, owner: str) -> None:
    """Delete the project row, its profile and its session bindings.
    The sessions themselves survive as ordinary chats."""
    _owned_row(db, Project, project_id, owner)
    try:
        if inspect(db.get_bind()).has_table("project_profiles"):
            db.execute(
                text("DELETE FROM project_profiles WHERE project_id = :pid"),
                {"pid": project_id},
            )
    except Exception:
        logger.warning("project_profiles cleanup skipped for %s", project_id,
                       exc_info=True)
    db.query(SessionProject).filter(SessionProject.project_id == project_id).delete(
        synchronize_session=False
    )
    db.query(ProjectMember).filter(ProjectMember.project_id == project_id).delete(
        synchronize_session=False
    )
    row = db.query(Project).filter(Project.id == project_id).first()
    if row is not None:
        db.delete(row)


# ── Factory ──


class ArchiveBody(BaseModel):
    kind: str
    id: str
    archived: bool


def setup_library_routes(session_manager=None) -> APIRouter:
    """Build the Unified Library router. ``session_manager`` is optional;
    when provided it is used for chat deletions and archive toggles so
    in-memory session state stays consistent."""

    router = APIRouter(prefix="/api/library", tags=["library"])

    @router.get("")
    def list_library(
        request: Request,
        kind: str = Query(default="all"),
        q: str = Query(default=""),
        archived: bool = Query(default=False),
        limit: int = Query(default=50),
    ):
        owner = require_authenticated_request(request)
        kind_key = (kind or "all").strip().lower()
        if kind_key not in ("all", *KINDS):
            raise HTTPException(400, f"Unknown library kind: {kind}")
        limit = _clamp_limit(limit)
        q_clean = (q or "").strip()
        pattern = _like_pattern(q_clean)

        db = SessionLocal()
        try:
            # Counts mirror exactly what each tab would show (owner + q +
            # archived applied), so the badges stay truthful while typing.
            counts = {
                name: _kind_query(db, model, owner, pattern, bool(q_clean),
                                  archived).count()
                for name, model in (
                    ("chat", DbSession), ("document", Document),
                    ("note", Note), ("image", GalleryImage),
                    ("project", Project),
                )
            }

            wanted = KINDS if kind_key == "all" else (kind_key,)
            collected: List[Dict[str, Any]] = []

            def kind_query(model):
                return _kind_query(db, model, owner, pattern, bool(q_clean),
                                   archived)

            if "chat" in wanted:
                collected.extend(_chat_items(kind_query(DbSession).all()))
            if "document" in wanted:
                collected.extend(_document_items(kind_query(Document).all()))
            if "note" in wanted:
                collected.extend(_note_items(kind_query(Note).all()))
            if "image" in wanted:
                collected.extend(_image_items(kind_query(GalleryImage).all()))
            if "project" in wanted:
                collected.extend(_project_items(
                    kind_query(Project).all(), _project_descriptions(db)))

            collected.sort(key=lambda item: item["_sort_dt"], reverse=True)
            items = [{k: v for k, v in item.items() if k != "_sort_dt"}
                     for item in collected[:limit]]
            return {"items": items, "counts": counts}
        finally:
            db.close()

    @router.post("/archive")
    def archive_library_item(request: Request, body: ArchiveBody):
        owner = require_authenticated_request(request)
        kind_key = (body.kind or "").strip().lower()
        item_id = (body.id or "").strip()
        if not item_id:
            raise HTTPException(400, "id is required")
        if kind_key != "chat":
            raise HTTPException(
                400,
                f"Archiving is not supported for '{kind_key}' items "
                "(only chats have an archive lifecycle in the Library)",
            )

        db = SessionLocal()
        try:
            row = _owned_row(db, DbSession, item_id, owner)
            row.archived = bool(body.archived)
            row.updated_at = utcnow_naive()
            db.commit()
            # Keep the in-memory session manager in sync when wired.
            if session_manager is not None:
                try:
                    if item_id in session_manager.sessions:
                        session_manager.sessions[item_id].archived = row.archived
                except Exception:
                    pass  # non-fatal — the DB row is the source of truth
            return {
                "ok": True,
                "kind": "chat",
                "id": item_id,
                "archived": bool(row.archived),
            }
        except HTTPException:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            logger.exception("Library archive toggle failed for %s", item_id)
            raise HTTPException(500, "Failed to update archive state")
        finally:
            db.close()

    @router.delete("/{kind}/{item_id}")
    def delete_library_item(request: Request, kind: str, item_id: str):
        owner = require_authenticated_request(request)
        kind_key = (kind or "").strip().lower()
        item_id = (item_id or "").strip()
        if kind_key not in DELETABLE_KINDS:
            raise HTTPException(400, f"Cannot delete '{kind}' items from the library")
        if not item_id:
            raise HTTPException(400, "id is required")

        db = SessionLocal()
        try:
            if kind_key == "chat":
                _delete_chat(db, item_id, owner, session_manager)
            elif kind_key == "document":
                _delete_document(db, item_id, owner)
            elif kind_key == "note":
                _delete_note(db, item_id, owner)
            elif kind_key == "project":
                _delete_project(db, item_id, owner)
            db.commit()
            logger.info("Library deleted %s %s", kind_key, item_id)
            return {"ok": True}
        except HTTPException:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            logger.exception("Library delete failed for %s %s", kind_key, item_id)
            raise HTTPException(500, "Failed to delete item")
        finally:
            db.close()

    return router
