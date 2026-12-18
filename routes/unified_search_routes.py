"""Unified search API - one endpoint across the caller's files, chats,
notes, documents, and projects."""
import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query, Request

import src.unified_search as unified_search
from src.auth_helpers import effective_user

logger = logging.getLogger(__name__)


def setup_unified_search_routes() -> APIRouter:
    """Setup the unified search route (no prefix; path is absolute)."""

    router = APIRouter(tags=["search"])

    @router.get("/api/search/all")
    async def search_all(
        request: Request,
        q: str = Query(default=""),
        types: str = Query(default=""),
        limit: int = Query(default=10, ge=1, le=25),
    ):
        """Search all entity types owned by the caller.

        ``types`` is a comma-separated subset of
        files,chats,notes,documents,projects; empty means "search
        everything". The blocking DB work runs in a thread so the event
        loop stays free.
        """
        owner = effective_user(request)
        if not owner:
            raise HTTPException(401, "Authentication required")

        type_list = [t.strip() for t in (types or "").split(",") if t.strip()] or None
        return await asyncio.to_thread(
            unified_search.search, owner, q, type_list, limit
        )

    return router