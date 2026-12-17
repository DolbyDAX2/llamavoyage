"""Image-generation endpoint spec parsing and fallback helpers.

The settings UI encodes an endpoint-bound image model as
``endpoint:<endpoint_id>::<model_id>`` (see static/js/settings/imageModels.js),
while plain model IDs are stored verbatim. This module turns such specs into
concrete runtime values (base URL, model ID, request headers) and builds the
ordered candidate list used when generation falls back between models.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence, Tuple

from core.database import ModelEndpoint, SessionLocal
from src.auth_helpers import owner_filter
from src.endpoint_resolver import resolve_endpoint_runtime

_ENDPOINT_SPEC_PREFIX = "endpoint:"
_ENDPOINT_SPEC_SEPARATOR = "::"


def parse_endpoint_model_spec(spec: Optional[str]) -> Tuple[Optional[str], str]:
    """Split an ``endpoint:<id>::<model>`` spec into (endpoint_id, model_id).

    Plain model IDs (no ``endpoint:`` prefix) return ``(None, model_id)``.
    Empty/None specs return ``(None, "")``.
    """
    raw = str(spec or "").strip()
    if raw.startswith(_ENDPOINT_SPEC_PREFIX) and _ENDPOINT_SPEC_SEPARATOR in raw:
        remainder = raw[len(_ENDPOINT_SPEC_PREFIX):]
        endpoint_id, _, model_id = remainder.partition(_ENDPOINT_SPEC_SEPARATOR)
        return endpoint_id.strip(), model_id.strip()
    return None, raw


def resolve_endpoint_model_runtime(
    endpoint_id: str,
    model_id: str,
    owner: Optional[str] = None,
) -> Tuple[str, str, Dict[str, str]]:
    """Resolve a registered endpoint to (base_url, model_id, headers).

    Raises ``ValueError`` when the endpoint does not exist, is disabled, or
    resolves to an empty base URL. ``headers`` always carries a JSON content
    type plus a bearer ``Authorization`` header when the endpoint has an API
    key.
    """
    db = SessionLocal()
    try:
        query = db.query(ModelEndpoint).filter(
            ModelEndpoint.id == endpoint_id,
            ModelEndpoint.is_enabled == True,  # noqa: E712
        )
        if owner:
            query = owner_filter(query, ModelEndpoint, owner)
        ep = query.first()
        if ep is None:
            raise ValueError(
                f"Image endpoint '{endpoint_id}' not found or disabled"
            )
        base_url, api_key = resolve_endpoint_runtime(ep, owner=owner)
        base_url = str(base_url or "").strip()
        if not base_url:
            raise ValueError(
                f"Image endpoint '{endpoint_id}' has no usable base URL"
            )
    finally:
        db.close()

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return base_url, str(model_id or "").strip(), headers


def build_image_candidate_specs(
    primary_spec: Optional[str],
    configured_spec: Optional[str],
    fallbacks: Optional[Sequence[Any]] = None,
) -> list:
    """Ordered, deduplicated, non-empty candidate specs.

    Order: ``primary_spec``, ``configured_spec``, then ``fallbacks``.
    Duplicates keep their first position; blank/None entries are dropped.
    """
    candidates: list = []
    seen: set = set()

    def _append(value: Any) -> None:
        spec = str(value or "").strip()
        if not spec or spec in seen:
            return
        seen.add(spec)
        candidates.append(spec)

    _append(primary_spec)
    _append(configured_spec)
    if isinstance(fallbacks, str):
        fallbacks = [fallbacks]
    for fallback in fallbacks or ():
        _append(fallback)
    return candidates
