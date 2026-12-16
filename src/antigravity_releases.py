"""Antigravity CLI release-version resolution and catalog model-limit extraction.

Keeps the user-agent CLI version in sync with the latest published Antigravity
CLI release (https://antigravity.google/api/releases.json) so the subscription
client advertises a current version, with:

* an explicit ``ANTIGRAVITY_USER_AGENT_VERSION`` env override,
* a thread-safe TTL cache (48 h success / 15 min error backoff),
* a pytest guard that never makes outbound calls during tests,
* extraction of per-model context/output limits from the fetchAvailableModels
  catalog so future models are capped by their advertised values instead of
  static heuristics.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

ANTIGRAVITY_RELEASES_URL = (
    os.environ.get("ANTIGRAVITY_RELEASES_URL", "").strip()
    or "https://antigravity.google/api/releases.json"
)
ANTIGRAVITY_CLI_VERSION_FALLBACK = "1.5.32"

_RELEASES_TTL_SECONDS = 172800.0
_RELEASES_ERROR_BACKOFF_SECONDS = 900.0

_version_cache_lock = threading.Lock()
_version_cache: Optional[Tuple[str, float]] = None  # (version, monotonic expiry)


def parse_semver(version: object) -> Optional[Tuple[int, ...]]:
    """Parse a loose semver string into a tuple of ints.

    Accepts an optional leading ``v``/``V`` and ignores ``-pre-release`` /
    ``+build`` suffixes. Returns ``None`` for anything invalid or empty.
    """
    if not isinstance(version, str):
        return None
    raw = version.strip()
    if raw[:1] in ("v", "V"):
        raw = raw[1:]
    for sep in ("-", "+"):
        idx = raw.find(sep)
        if idx >= 0:
            raw = raw[:idx]
    raw = raw.strip()
    if not raw:
        return None
    parts = raw.split(".")
    out = []
    for part in parts:
        if not part.isdigit():
            return None
        out.append(int(part))
    return tuple(out) if out else None


def pick_higher_version(
    candidate: object,
    fallback: str = ANTIGRAVITY_CLI_VERSION_FALLBACK,
) -> str:
    """Return the normalized candidate when it is higher than ``fallback``.

    Comparison is done on zero-padded semver tuples so ``16.49`` beats
    ``1.5.32``. Invalid candidates always resolve to ``fallback``.
    """
    cand = parse_semver(candidate)
    if cand is None:
        return fallback
    base = parse_semver(fallback)
    if base is None:
        base = parse_semver(ANTIGRAVITY_CLI_VERSION_FALLBACK) or (0,)
    length = max(len(cand), len(base))
    cand_padded = cand + (0,) * (length - len(cand))
    base_padded = base + (0,) * (length - len(base))
    if cand_padded > base_padded:
        raw = str(candidate).strip()
        if raw[:1] in ("v", "V"):
            raw = raw[1:]
        return raw
    return fallback


def clear_release_version_cache() -> None:
    """Drop the cached CLI version (used by tests and forced refreshes)."""
    global _version_cache
    with _version_cache_lock:
        _version_cache = None


def _cache_version(version: str, ttl_seconds: float) -> None:
    global _version_cache
    with _version_cache_lock:
        _version_cache = (version, time.monotonic() + ttl_seconds)


def resolve_antigravity_cli_version(
    *,
    fallback: str = ANTIGRAVITY_CLI_VERSION_FALLBACK,
    timeout: float = 2.5,
    force_refresh: bool = False,
) -> str:
    """Resolve the CLI version to advertise in the Antigravity user agent.

    Resolution order:
    1. ``ANTIGRAVITY_USER_AGENT_VERSION`` env override (immediate).
    2. Thread-safe TTL cache (unless ``force_refresh``).
    3. Under pytest, return ``fallback`` without any outbound call.
    4. Fetch ``ANTIGRAVITY_RELEASES_URL`` and keep the higher of the remote
       version and ``fallback``. Successes cache for ``_RELEASES_TTL_SECONDS``;
       errors / non-200 / invalid JSON cache ``fallback`` for
       ``_RELEASES_ERROR_BACKOFF_SECONDS``.
    """
    env_override = os.environ.get("ANTIGRAVITY_USER_AGENT_VERSION", "").strip()
    if env_override:
        return env_override

    if not force_refresh:
        with _version_cache_lock:
            cached = _version_cache
        if cached is not None:
            version, expires_at = cached
            if time.monotonic() < expires_at:
                return version

    if os.environ.get("PYTEST_CURRENT_TEST") and not force_refresh:
        return fallback

    try:
        resp = httpx.get(ANTIGRAVITY_RELEASES_URL, timeout=timeout, follow_redirects=True)
        if resp.status_code != 200:
            raise ValueError(f"releases endpoint returned HTTP {resp.status_code}")
        payload = resp.json()
        remote_version = payload["latest"]["cli"]["version"]
        resolved = pick_higher_version(remote_version, fallback)
        _cache_version(resolved, _RELEASES_TTL_SECONDS)
        return resolved
    except Exception:
        _cache_version(fallback, _RELEASES_ERROR_BACKOFF_SECONDS)
        return fallback


def extract_catalog_model_limits(raw_info: Any) -> Dict[str, int]:
    """Extract positive integer token limits from a fetchAvailableModels entry.

    ``maxTokens`` → ``context_window`` and ``maxOutputTokens`` →
    ``max_output_tokens``. Missing, non-positive, bool, or non-int values are
    omitted so callers can distinguish "advertised" from "unknown".
    """
    limits: Dict[str, int] = {}
    if not isinstance(raw_info, dict):
        return limits
    for source_key, target_key in (
        ("maxTokens", "context_window"),
        ("maxOutputTokens", "max_output_tokens"),
    ):
        value = raw_info.get(source_key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            continue
        limits[target_key] = value
    return limits


# ---------------------------------------------------------------------------
# Periodic Antigravity endpoint catalog refresh
# ---------------------------------------------------------------------------

_CATALOG_SYNC_TTL_SECONDS = 86400.0  # success: refresh at most once per 24 h
_CATALOG_SYNC_ERROR_BACKOFF_SECONDS = 1800.0  # failure: retry after 30 min

_catalog_sync_lock = threading.Lock()
# endpoint_id -> monotonic timestamp of the next allowed refresh attempt.
_catalog_sync_next: Dict[str, float] = {}
# endpoint_ids with a background refresh thread currently running.
_catalog_sync_inflight: Set[str] = set()


def clear_catalog_refresh_cache() -> None:
    """Drop every per-endpoint refresh TTL (used by tests and admin actions)."""
    with _catalog_sync_lock:
        _catalog_sync_next.clear()


def refresh_antigravity_endpoint_models(
    endpoint_id: str,
    owner: Optional[str] = None,
    *,
    force: bool = False,
) -> Optional[List[str]]:
    """Refresh one Antigravity endpoint's catalog cache from the subscription.

    Loads the ``ModelEndpoint`` row, resolves the provider credentials, fetches
    ``fetchAvailableModels``, and persists the model list into
    ``cached_models`` when it changed. Successes schedule the next attempt
    ``_CATALOG_SYNC_TTL_SECONDS`` ahead; errors back off for
    ``_CATALOG_SYNC_ERROR_BACKOFF_SECONDS``. Never raises: any failure is
    swallowed so callers (typically background threads) stay safe.
    """
    ep_id = str(endpoint_id or "").strip()
    if not ep_id:
        return None

    if not force:
        with _catalog_sync_lock:
            next_allowed = _catalog_sync_next.get(ep_id, 0.0)
        if time.monotonic() < next_allowed:
            return None

    try:
        from core.database import ModelEndpoint, SessionLocal
        from src.antigravity_subscription import (
            fetch_available_models,
            is_antigravity_subscription_base,
            resolve_runtime_credentials,
        )

        db = SessionLocal()
        try:
            ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == ep_id).first()
            if (
                ep is None
                or not ep.is_enabled
                or not str(ep.provider_auth_id or "").strip()
                or not is_antigravity_subscription_base(ep.base_url or "")
            ):
                return None
            creds = resolve_runtime_credentials(ep.provider_auth_id, owner)
            models = fetch_available_models(creds["api_key"])
            if models:
                try:
                    existing = json.loads(ep.cached_models or "[]")
                except (TypeError, ValueError):
                    existing = []
                if models != existing:
                    ep.cached_models = json.dumps(models)
                    db.commit()
            with _catalog_sync_lock:
                _catalog_sync_next[ep_id] = (
                    time.monotonic() + _CATALOG_SYNC_TTL_SECONDS
                )
            return models or None
        finally:
            db.close()
    except Exception:
        with _catalog_sync_lock:
            _catalog_sync_next[ep_id] = (
                time.monotonic() + _CATALOG_SYNC_ERROR_BACKOFF_SECONDS
            )
        return None


def schedule_antigravity_catalog_refresh(
    endpoint_id: str,
    owner: Optional[str] = None,
) -> bool:
    """Spawn a daemon thread to refresh one endpoint's catalog when due.

    Returns ``True`` only when a background refresh was actually started.
    Under pytest this always returns ``False`` without spawning anything, so
    unit-test runs never grow background DB threads.
    """
    ep_id = str(endpoint_id or "").strip()
    if not ep_id:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False

    with _catalog_sync_lock:
        next_allowed = _catalog_sync_next.get(ep_id, 0.0)
        if time.monotonic() < next_allowed:
            return False
        if ep_id in _catalog_sync_inflight:
            return False
        _catalog_sync_inflight.add(ep_id)

    def _run() -> None:
        try:
            refresh_antigravity_endpoint_models(ep_id, owner)
        finally:
            with _catalog_sync_lock:
                _catalog_sync_inflight.discard(ep_id)

    thread = threading.Thread(
        target=_run,
        name=f"antigravity-catalog-refresh-{ep_id}",
        daemon=True,
    )
    thread.start()
    return True