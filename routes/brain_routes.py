"""Brain / Markdown vault — additive owner-scoped note store.

A lightweight Obsidian-style Markdown vault layered on top of the database:

    GET    /api/brain/notes              → {"notes": [{"slug", "title",
                                      "tags", "links", "size", "updated_at"}]}
    GET    /api/brain/notes/{slug}       → {"slug", "title", "content", "tags",
                                            "links", "backlinks", "updated_at"}
    PUT    /api/brain/notes/{slug}       → body {"content": str} (create/overwrite)
    DELETE /api/brain/notes/{slug}       → {"ok": true, "slug": ...}
    GET    /api/brain/graph              → {"nodes": [{"id", "title", "tags",
                                            "degree"}], "edges": [{"source", "target"}]}
    POST   /api/brain/sync-notes         → one-way export of Note rows as
                                           Markdown; {"exported": N, "skipped": M}

Notes live as ``.md`` files under ``<DATA_DIR>/brain/<safe_owner>/``. Slugs are
restricted to ``[A-Za-z0-9_-]`` and every path is resolved with
``os.path.realpath`` and verified to stay strictly inside the owner's vault —
no ``..``, ``/``, ``\\`` or null bytes can ever escape it.

Wiki conventions parsed from each file:
  * ``[[note-slug]]`` / ``[[note-slug|alias]]`` — outgoing links (backlinks are
    computed by scanning the other notes in the vault).
  * YAML frontmatter ``tags:`` (comma list or ``- item`` lines) plus inline
    ``#tag`` mentions in the body.
  * Title: frontmatter ``title:``, else the first ``# heading``, else the slug.

Additive module: the app mounts it with ``app.include_router(setup_brain_routes())``.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from core.atomic_io import atomic_write_text
from core.database import Note, SessionLocal
from src.auth_helpers import owner_filter, require_authenticated_request
from src.constants import DATA_DIR

logger = logging.getLogger(__name__)

# Slugs double as filenames: only word characters, must start alnum. This
# regex rejects "..", "/", "\" and null bytes by construction (none of them
# are in the allowed class), and the length cap keeps paths sane.
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_OWNER_STRIP_RE = re.compile(r"[^a-zA-Z0-9_-]")
_WIKI_LINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_INLINE_TAG_RE = re.compile(r"(?<![A-Za-z0-9_])#([A-Za-z][A-Za-z0-9_-]*)")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$")
_MAX_NOTE_BYTES = 2 * 1024 * 1024  # refuse to parse pathological files


class NoteContentBody(BaseModel):
    content: str


# ── Path safety ──


def _brain_root() -> str:
    return os.path.join(DATA_DIR, "brain")


def _safe_owner(owner: str) -> str:
    """Filesystem-safe owner bucket name; ``_default`` when nothing survives."""
    cleaned = _OWNER_STRIP_RE.sub("", owner or "")
    return cleaned or "_default"


def _validate_slug(slug: str) -> str:
    """Reject anything that is not a plain, flat, safe slug."""
    if not isinstance(slug, str) or not slug:
        raise HTTPException(400, "slug is required")
    if "\x00" in slug or "/" in slug or "\\" in slug or ".." in slug:
        raise HTTPException(400, "Invalid slug")
    if not _SLUG_RE.match(slug):
        raise HTTPException(400, f"Invalid slug: {slug!r}")
    return slug


def _vault_dir(owner: str) -> str:
    """Resolved vault directory for ``owner``, guaranteed to sit strictly
    inside the brain root (realpath defeats symlink tricks)."""
    safe = _safe_owner(owner)
    root = os.path.realpath(_brain_root())
    vault = os.path.realpath(os.path.join(root, safe))
    if vault == root or not vault.startswith(root + os.sep):
        raise HTTPException(400, "Invalid owner vault path")
    return vault


def _note_path(vault: str, slug: str) -> str:
    """Resolved ``vault/<slug>.md`` that must stay strictly inside ``vault``."""
    _validate_slug(slug)
    path = os.path.realpath(os.path.join(vault, f"{slug}.md"))
    if os.path.dirname(path) != vault:
        raise HTTPException(400, "Invalid note path")
    return path


def _list_note_slugs(vault: str) -> List[str]:
    try:
        entries = os.listdir(vault)
    except FileNotFoundError:
        return []
    slugs = []
    for name in entries:
        if not name.endswith(".md"):
            continue
        slug = name[:-3]
        if not _SLUG_RE.match(slug):
            continue
        full = os.path.join(vault, name)
        # Symlinks are never part of the vault: they could point outside it.
        if os.path.islink(full):
            continue
        if os.path.isfile(full):
            slugs.append(slug)
    slugs.sort()
    return slugs


# ── Parsing helpers ──


def _read_note_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(_MAX_NOTE_BYTES)
    except OSError:
        return ""


def _strip_fenced_code(content: str) -> str:
    """Drop fenced code blocks so tags/links inside examples don't count."""
    out: List[str] = []
    in_fence = False
    for line in content.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _split_frontmatter(content: str) -> Tuple[Dict[str, str], str]:
    """Parse a leading ``---`` YAML-ish block into flat string fields.

    Deliberately minimal (no yaml dependency): ``key: value`` pairs plus
    ``tags:`` followed by ``- item`` list lines. Anything else is ignored.
    """
    fields: Dict[str, str] = {}
    if not content.startswith("---"):
        return fields, content
    lines = content.splitlines()
    body_start = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            body_start = idx + 1
            break
    if body_start is None:
        return fields, content

    pending_tags: Optional[str] = None  # key collecting list items
    for line in lines[1:body_start]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and pending_tags:
            fields[pending_tags].append(stripped[2:].strip())
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "tags":
            if value:
                fields["tags"] = [t.strip() for t in value.split(",") if t.strip()]
                pending_tags = None
            else:
                fields["tags"] = []
                pending_tags = "tags"
        else:
            fields[key] = value
            pending_tags = None
    return fields, "\n".join(lines[body_start:])


def _parse_wiki_links(content: str) -> List[str]:
    """Ordered unique ``[[target]]`` slugs (``[[target|alias]]`` → target)."""
    seen: Dict[str, None] = {}
    for match in _WIKI_LINK_RE.finditer(content):
        target = match.group(1).split("|", 1)[0].strip()
        if target and target not in seen:
            seen[target] = None
    return list(seen)


def _parse_tags(frontmatter: Dict[str, str], body: str) -> List[str]:
    tags: List[str] = []
    for tag in frontmatter.get("tags") or []:
        tag = str(tag).strip().lstrip("#")
        if tag and tag not in tags:
            tags.append(tag)
    clean_body = _strip_fenced_code(body)
    for match in _INLINE_TAG_RE.finditer(clean_body):
        tag = match.group(1)
        if tag not in tags:
            tags.append(tag)
    return tags


def _title_for(frontmatter: Dict[str, str], body: str, slug: str) -> str:
    title = (frontmatter.get("title") or "").strip()
    if title:
        return title
    for line in body.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            return match.group(1).strip()
    return slug.replace("-", " ").replace("_", " ").strip() or slug


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _mtime_iso(path: str) -> Optional[str]:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    return _iso_utc(datetime.fromtimestamp(mtime, tz=timezone.utc))


def _note_payload(vault: str, slug: str) -> Optional[Dict[str, Any]]:
    """Full note dict for GET /notes/{slug}, or None when the file is absent."""
    # _note_path re-validates the slug and refuses symlinked/escaping paths.
    path = _note_path(vault, slug)
    if not os.path.isfile(path):
        return None
    content = _read_note_text(path)
    frontmatter, body = _split_frontmatter(content)
    links = _parse_wiki_links(content)
    return {
        "slug": slug,
        "title": _title_for(frontmatter, body, slug),
        "content": content,
        "tags": _parse_tags(frontmatter, body),
        "links": links,
        "backlinks": _backlinks_for(vault, slug),
        "updated_at": _mtime_iso(path),
    }


def _backlinks_for(vault: str, slug: str) -> List[str]:
    """Slugs of other notes whose bodies reference ``[[slug]]``."""
    backlinks: List[str] = []
    for other in _list_note_slugs(vault):
        if other == slug:
            continue
        content = _read_note_text(os.path.join(vault, f"{other}.md"))
        if slug in _parse_wiki_links(content):
            backlinks.append(other)
    return backlinks


def _summary_payload(vault: str, slug: str) -> Optional[Dict[str, Any]]:
    # _note_path re-validates the slug and refuses symlinked/escaping paths.
    path = _note_path(vault, slug)
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    content = _read_note_text(path)
    frontmatter, body = _split_frontmatter(content)
    return {
        "slug": slug,
        "title": _title_for(frontmatter, body, slug),
        "tags": _parse_tags(frontmatter, body),
        "links": _parse_wiki_links(content),
        "size": size,
        "updated_at": _mtime_iso(path),
    }


# ── Sync (Note rows → Markdown) ──


def _slug_for_note(note: Note, used: set) -> str:
    """Filesystem-safe slug derived from a Note id, unique within the batch."""
    base = _OWNER_STRIP_RE.sub("-", str(note.id or "")).strip("-") or "note"
    if not base[0].isalnum():
        base = f"n-{base}"
    base = base[:120]
    slug = base
    suffix = 2
    while slug in used:
        slug = f"{base}-{suffix}"
        suffix += 1
    used.add(slug)
    return slug


def _note_to_markdown(note: Note) -> str:
    parts: List[str] = []
    title = (note.title or "").strip()
    if title:
        parts.append(f"# {title}")
    content = (note.content or "").strip()
    if content:
        parts.append(content)
    if note.note_type == "checklist" and note.items:
        try:
            items = json.loads(note.items)
        except (TypeError, ValueError):
            items = []
        lines: List[str] = []
        for item in items or []:
            if isinstance(item, dict):
                text = str(item.get("text") or "").strip()
                if text:
                    lines.append(f"- [{'x' if item.get('done') else ' '}] {text}")
            elif isinstance(item, str) and item.strip():
                lines.append(f"- [ ] {item.strip()}")
        if lines:
            parts.append("\n".join(lines))
    return "\n\n".join(parts) + ("\n" if parts else "")


def _sync_notes(owner: str) -> Dict[str, int]:
    vault = _vault_dir(owner)
    os.makedirs(vault, exist_ok=True)
    db = SessionLocal()
    try:
        query = owner_filter(db.query(Note), Note, owner, include_shared=False)
        rows = query.all()
    finally:
        db.close()

    exported = 0
    skipped = 0
    used: set = set()
    for note in rows:
        slug = _slug_for_note(note, used)
        markdown = _note_to_markdown(note)
        if not markdown.strip():
            skipped += 1
            continue
        path = _note_path(vault, slug)
        # Never clobber a file unless it is missing or the Note is newer.
        if os.path.exists(path):
            try:
                file_dt = datetime.fromtimestamp(
                    os.path.getmtime(path), tz=timezone.utc).replace(tzinfo=None)
            except OSError:
                file_dt = None
            note_dt = note.updated_at
            if note_dt is not None and file_dt is not None and file_dt >= note_dt:
                skipped += 1
                continue
        try:
            atomic_write_text(path, markdown, reject_symlink=True)
            exported += 1
        except OSError:
            logger.warning("brain: failed to export note %s", slug, exc_info=True)
            skipped += 1
    return {"exported": exported, "skipped": skipped}


# ── Router ──


def setup_brain_routes() -> APIRouter:
    """Build the Brain vault router (owner-scoped, Markdown-on-disk)."""

    router = APIRouter(prefix="/api/brain", tags=["brain"])

    @router.get("/notes")
    def list_notes(request: Request):
        owner = require_authenticated_request(request)
        vault = _vault_dir(owner)
        notes = []
        for slug in _list_note_slugs(vault):
            payload = _summary_payload(vault, slug)
            if payload is not None:
                notes.append(payload)
        notes.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
        return {"notes": notes}

    @router.get("/notes/{slug}")
    def get_note(request: Request, slug: str):
        owner = require_authenticated_request(request)
        vault = _vault_dir(owner)
        payload = _note_payload(vault, _validate_slug(slug))
        if payload is None:
            raise HTTPException(404, "Note not found")
        return payload

    @router.put("/notes/{slug}")
    def put_note(request: Request, slug: str, body: NoteContentBody):
        owner = require_authenticated_request(request)
        vault = _vault_dir(owner)
        slug = _validate_slug(slug)
        os.makedirs(vault, exist_ok=True)
        path = _note_path(vault, slug)
        content = body.content if isinstance(body.content, str) else ""
        try:
            atomic_write_text(path, content, reject_symlink=True)
        except OSError:
            raise HTTPException(500, "Could not save note")
        payload = _note_payload(vault, slug)
        if payload is None:  # pragma: no cover — we just wrote it
            raise HTTPException(500, "Could not save note")
        return payload

    @router.delete("/notes/{slug}")
    def delete_note(request: Request, slug: str):
        owner = require_authenticated_request(request)
        vault = _vault_dir(owner)
        path = _note_path(vault, _validate_slug(slug))
        if not os.path.isfile(path):
            raise HTTPException(404, "Note not found")
        try:
            os.unlink(path)
        except OSError:
            raise HTTPException(500, "Could not delete note")
        return {"ok": True, "slug": slug}

    @router.get("/graph")
    def graph(request: Request):
        owner = require_authenticated_request(request)
        vault = _vault_dir(owner)
        slugs = set(_list_note_slugs(vault))

        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, str]] = []
        degree: Dict[str, int] = {slug: 0 for slug in slugs}
        seen_edges: set = set()

        for slug in sorted(slugs):
            content = _read_note_text(os.path.join(vault, f"{slug}.md"))
            frontmatter, body = _split_frontmatter(content)
            nodes.append({
                "id": slug,
                "title": _title_for(frontmatter, body, slug),
                "tags": _parse_tags(frontmatter, body),
                "degree": 0,
            })
            for target in _parse_wiki_links(content):
                if target == slug or target not in slugs:
                    continue
                key = (slug, target)
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                edges.append({"source": slug, "target": target})
                degree[slug] = degree.get(slug, 0) + 1
                degree[target] = degree.get(target, 0) + 1

        for node in nodes:
            node["degree"] = degree.get(node["id"], 0)
        return {"nodes": nodes, "edges": edges}

    @router.post("/sync-notes")
    def sync_notes(request: Request):
        owner = require_authenticated_request(request)
        return _sync_notes(owner)

    return router