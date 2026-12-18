"""Project API - owner-scoped CRUD for projects and session/project binding.

Follows the factory convention of ``routes/workspace_routes.py`` /
``routes/session_routes.py``: ``setup_project_routes(...)`` builds and returns
an ``APIRouter``; nothing is registered at import time.

Per-project free-text fields (description / cwd / instructions) live in a
companion table ``project_profiles`` created lazily with idempotent DDL so
``core/database.py`` stays untouched.
"""
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, text

from core.database import (
    SessionLocal,
    engine,
    Project,
    SessionProject,
    Session,
    utcnow_naive,
)
from src.auth_helpers import require_authenticated_request
from routes.session_routes import _verify_session_owner

logger = logging.getLogger(__name__)

_MAX_NAME_LEN = 120

# Companion table for the fields the ORM Project model doesn't carry. Created
# lazily on first access; CREATE TABLE IF NOT EXISTS makes it idempotent.
_PROFILE_DDL = text(
    "CREATE TABLE IF NOT EXISTS project_profiles ("
    "project_id TEXT PRIMARY KEY, "
    "description TEXT DEFAULT '', "
    "cwd TEXT DEFAULT '', "
    "instructions TEXT DEFAULT '', "
    "updated_at TEXT)"
)

_profiles_ready = False


def _ensure_profile_table(db) -> None:
    """Create the ``project_profiles`` companion table if it is missing."""
    if db is None:
        with engine.begin() as conn:
            conn.execute(_PROFILE_DDL)
        return
    db.execute(_PROFILE_DDL)
    db.commit()


def _get_db():
    """Open a session, ensuring the companion table exists exactly once."""
    global _profiles_ready
    db = SessionLocal()
    try:
        if not _profiles_ready:
            _ensure_profile_table(db)
            _profiles_ready = True
        return db
    except Exception:
        db.close()
        raise


class ProjectIn(BaseModel):
    # Emptiness/length of ``name`` is validated in _validate_name so both
    # cases return a uniform 400 instead of a pydantic 422.
    name: str = ""
    description: str = ""
    cwd: str = ""
    instructions: str = ""


class SessionAssignIn(BaseModel):
    session_id: str


def _owner(request: Request) -> str:
    """Authenticated owner for owner-scoped project data.

    ``require_authenticated_request`` accepts a browser session or a bearer
    API token (resolving it back to its minting owner) and raises 401/403 for
    unauthenticated callers.
    """
    return require_authenticated_request(request)


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _validate_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise HTTPException(400, "Project name must not be empty")
    if len(cleaned) > _MAX_NAME_LEN:
        raise HTTPException(400, f"Project name must be at most {_MAX_NAME_LEN} characters")
    return cleaned


def _get_profile(db, project_id: str) -> dict:
    row = db.execute(
        text(
            "SELECT description, cwd, instructions, updated_at "
            "FROM project_profiles WHERE project_id = :pid"
        ),
        {"pid": project_id},
    ).fetchone()
    if row is None:
        return {"description": "", "cwd": "", "instructions": "", "updated_at": None}
    return {
        "description": row[0] or "",
        "cwd": row[1] or "",
        "instructions": row[2] or "",
        "updated_at": row[3],
    }


def _upsert_profile(db, project_id: str, description: str, cwd: str, instructions: str) -> None:
    """Insert-or-update the profile row (dialect-agnostic upsert)."""
    now = utcnow_naive().isoformat()
    existing = db.execute(
        text("SELECT project_id FROM project_profiles WHERE project_id = :pid"),
        {"pid": project_id},
    ).fetchone()
    if existing is None:
        db.execute(
            text(
                "INSERT INTO project_profiles "
                "(project_id, description, cwd, instructions, updated_at) "
                "VALUES (:pid, :description, :cwd, :instructions, :updated_at)"
            ),
            {
                "pid": project_id,
                "description": description or "",
                "cwd": cwd or "",
                "instructions": instructions or "",
                "updated_at": now,
            },
        )
    else:
        db.execute(
            text(
                "UPDATE project_profiles SET description = :description, cwd = :cwd, "
                "instructions = :instructions, updated_at = :updated_at "
                "WHERE project_id = :pid"
            ),
            {
                "pid": project_id,
                "description": description or "",
                "cwd": cwd or "",
                "instructions": instructions or "",
                "updated_at": now,
            },
        )


def _project_dict(db, project: Project, session_count: Optional[int] = None) -> dict:
    profile = _get_profile(db, project.id)
    return {
        "id": project.id,
        "name": project.name,
        "description": profile["description"],
        "cwd": profile["cwd"],
        "instructions": profile["instructions"],
        "session_count": session_count if session_count is not None else 0,
        "created_at": _iso(project.created_at),
        "updated_at": _iso(project.updated_at),
    }


def _get_owned_project(db, project_id: str, owner: str) -> Project:
    project = db.query(Project).filter(
        Project.id == project_id, Project.owner == owner
    ).first()
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


def setup_project_routes(session_manager=None) -> APIRouter:
    """Setup project routes. ``session_manager`` is used to validate session
    ownership when attaching sessions (mirrors session_routes' ghost check)."""

    router = APIRouter(prefix="/api/projects", tags=["projects"])

    @router.get("")
    def list_projects(request: Request):
        """List the caller's projects with profile fields and session counts."""
        owner = _owner(request)
        db = _get_db()
        try:
            projects = (
                db.query(Project)
                .filter(Project.owner == owner)
                .order_by(Project.updated_at.desc())
                .all()
            )
            ids = [p.id for p in projects]
            counts = {}
            if ids:
                rows = (
                    db.query(SessionProject.project_id, func.count(SessionProject.session_id))
                    .filter(SessionProject.project_id.in_(ids))
                    .group_by(SessionProject.project_id)
                    .all()
                )
                counts = {pid: cnt for pid, cnt in rows}
            return {
                "projects": [
                    _project_dict(db, p, session_count=counts.get(p.id, 0)) for p in projects
                ]
            }
        finally:
            db.close()

    @router.post("", status_code=201)
    def create_project(request: Request, body: ProjectIn):
        """Create a project owned by the caller."""
        owner = _owner(request)
        name = _validate_name(body.name)
        project_id = uuid.uuid4().hex

        db = _get_db()
        try:
            project = Project(id=project_id, name=name, owner=owner)
            db.add(project)
            _upsert_profile(db, project_id, body.description, body.cwd, body.instructions)
            db.commit()
            db.refresh(project)
            return _project_dict(db, project, session_count=0)
        finally:
            db.close()

    @router.get("/{project_id}")
    def get_project(project_id: str, request: Request):
        """Return one project (owner-only) with its bound sessions."""
        owner = _owner(request)
        db = _get_db()
        try:
            project = _get_owned_project(db, project_id, owner)
            sessions = (
                db.query(Session)
                .join(SessionProject, SessionProject.session_id == Session.id)
                .filter(SessionProject.project_id == project_id, Session.owner == owner)
                .order_by(Session.updated_at.desc())
                .all()
            )
            data = _project_dict(db, project, session_count=len(sessions))
            data["sessions"] = [
                {
                    "id": s.id,
                    "name": s.name,
                    "model": s.model,
                    "message_count": s.message_count or 0,
                    "updated_at": _iso(s.updated_at),
                }
                for s in sessions
            ]
            return data
        finally:
            db.close()

    @router.put("/{project_id}")
    def update_project(project_id: str, request: Request, body: ProjectIn):
        """Update name / description / cwd / instructions and bump revision."""
        owner = _owner(request)
        name = _validate_name(body.name)

        db = _get_db()
        try:
            project = _get_owned_project(db, project_id, owner)
            project.name = name
            project.revision = (project.revision or 0) + 1
            _upsert_profile(db, project_id, body.description, body.cwd, body.instructions)
            db.commit()
            db.refresh(project)
            return _project_dict(db, project)
        finally:
            db.close()

    @router.delete("/{project_id}")
    def delete_project(project_id: str, request: Request):
        """Delete the project, its profile row, and its session bindings.

        Session rows themselves are NOT deleted - they keep existing as
        ordinary chats.
        """
        owner = _owner(request)
        db = _get_db()
        try:
            _get_owned_project(db, project_id, owner)
            db.execute(
                text("DELETE FROM project_profiles WHERE project_id = :pid"),
                {"pid": project_id},
            )
            db.query(SessionProject).filter(SessionProject.project_id == project_id).delete()
            db.query(Project).filter(
                Project.id == project_id, Project.owner == owner
            ).delete()
            db.commit()
            return {"ok": True, "id": project_id}
        finally:
            db.close()

    @router.post("/{project_id}/sessions")
    def attach_session(project_id: str, request: Request, body: SessionAssignIn):
        """Bind a session (owned by the caller) to one of their projects."""
        owner = _owner(request)
        session_id = (body.session_id or "").strip()
        if not session_id:
            raise HTTPException(400, "session_id is required")

        db = _get_db()
        try:
            _get_owned_project(db, project_id, owner)
            # Verify the session belongs to the caller (DB row or in-memory
            # ghost), same gate session_routes uses.
            _verify_session_owner(request, session_id, session_manager)
            # The binding has a FK to sessions.id, so the session must exist
            # as a persisted row.
            if db.query(Session.id).filter(Session.id == session_id).first() is None:
                raise HTTPException(404, f"Session {session_id} not found")
            existing = (
                db.query(SessionProject)
                .filter(SessionProject.session_id == session_id)
                .first()
            )
            if existing is not None:
                existing.project_id = project_id
                existing.assigned_by = owner
            else:
                db.add(
                    SessionProject(
                        session_id=session_id, project_id=project_id, assigned_by=owner
                    )
                )
            db.commit()
            return {"ok": True, "project_id": project_id, "session_id": session_id}
        finally:
            db.close()

    @router.delete("/{project_id}/sessions/{session_id}")
    def detach_session(project_id: str, session_id: str, request: Request):
        """Remove a session binding from one of the caller's projects."""
        owner = _owner(request)
        db = _get_db()
        try:
            _get_owned_project(db, project_id, owner)
            db.query(SessionProject).filter(
                SessionProject.project_id == project_id,
                SessionProject.session_id == session_id,
            ).delete()
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    return router