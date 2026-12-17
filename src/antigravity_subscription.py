"""Built-in Google Antigravity subscription OAuth + Cloud Code Assist client.

Mirrors the ProviderAuthSession lifecycle of chatgpt_subscription.py while
talking directly to Google OAuth2 (PKCE) and Cloud Code Assist's
v1internal endpoints — no external antigravity-oauth-proxy process required.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import html as html_lib
import json
import logging
import os
import platform
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse
import uuid

from fastapi import HTTPException
import httpx

from core.database import ProviderAuthSession, SessionLocal

logger = logging.getLogger(__name__)

DEFAULT_ANTIGRAVITY_SUBSCRIPTION_BASE_URL = (
    os.environ.get("ANTIGRAVITY_SUBSCRIPTION_BASE_URL", "").strip()
    or "https://daily-cloudcode-pa.googleapis.com/antigravity"
)
ANTIGRAVITY_CLOUDCODE_BASE = (
    os.environ.get("ANTIGRAVITY_CLOUDCODE_BASE_URL", "").strip()
    or "https://daily-cloudcode-pa.googleapis.com"
).rstrip("/")
ANTIGRAVITY_SUBSCRIPTION_PROVIDER = "antigravity-subscription"
ANTIGRAVITY_SUBSCRIPTION_LEGACY_NAME = "Antigravity Subscription"
ANTIGRAVITY_ACCOUNT_LABEL_MAX_LENGTH = 40
ANTIGRAVITY_PROJECT_HEADER = "X-Odysseus-Antigravity-Project"

ANTIGRAVITY_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
ANTIGRAVITY_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
ANTIGRAVITY_USERINFO_URL = "https://www.googleapis.com/oauth2/v1/userinfo?alt=json"
ANTIGRAVITY_OAUTH_CLIENT_ID = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip()
ANTIGRAVITY_OAUTH_CLIENT_SECRET = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip()
ANTIGRAVITY_OAUTH_REDIRECT_URI = os.environ.get(
    "ANTIGRAVITY_OAUTH_REDIRECT_URI",
    "http://localhost:51121/oauth-callback",
)
ANTIGRAVITY_OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
)

_ANTIGRAVITY_USER_AGENT_VERSION = "1.5.32"
_REMOVED_MODEL_PREFIXES = ("claude-sonnet-4-6", "claude-opus-4-6", "gpt-oss-120b")
_PRIORITY_PREFIXES = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "gemini-3.8",
    "gemini-3.7",
    "gemini-3.6",
    "gemini-3.5",
    "gemini-3.1-pro",
    "gemini-3-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
)
_MODELS_CACHE_TTL_SECONDS = 3600.0
_USAGE_CACHE_TTL_SECONDS = 45.0

_REFRESH_LOCKS_GUARD = threading.Lock()
_REFRESH_LOCKS: Dict[str, threading.Lock] = {}
_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Dict[str, Dict[str, Any]] = {}
_PROJECT_BY_TOKEN_LOCK = threading.Lock()
_PROJECT_BY_TOKEN_FP: Dict[str, str] = {}
ANTIGRAVITY_MODEL_CATALOG_CACHE: Dict[str, Dict[str, Any]] = {}


class AntigravitySubscriptionError(RuntimeError):
    """Base error for Google Antigravity subscription failures."""


class AntigravitySubscriptionReauthRequired(AntigravitySubscriptionError):
    """Raised when stored OAuth credentials are invalid/revoked and need re-auth."""


class AntigravitySubscriptionRateLimited(AntigravitySubscriptionError):
    """Raised when Google Cloud Code Assist returns 429 rate limit."""


class AntigravitySubscriptionAuthNotFound(AntigravitySubscriptionError):
    """Raised when a referenced ProviderAuthSession does not exist or belong to owner."""


class AntigravityUsageUnavailable(AntigravitySubscriptionError):
    """Raised when Antigravity model/quota telemetry cannot be fetched."""

    def __init__(self, reason: str, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


class _UsageCache:
    """Short-lived per-auth quota cache mirroring chatgpt_subscription.USAGE_CACHE."""

    def __init__(self, ttl_seconds: float = _USAGE_CACHE_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def get(self, auth_id: str) -> Optional[Dict[str, Any]]:
        key = str(auth_id or "").strip()
        if not key:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            fetched_at, payload = entry
            if time.monotonic() - fetched_at > self._ttl:
                self._entries.pop(key, None)
                return None
            return dict(payload)

    def set(self, auth_id: str, payload: Dict[str, Any]) -> None:
        key = str(auth_id or "").strip()
        if not key:
            return
        with self._lock:
            self._entries[key] = (time.monotonic(), dict(payload))

    def invalidate(self, auth_id: Optional[str] = None) -> None:
        with self._lock:
            if auth_id is None:
                self._entries.clear()
            else:
                self._entries.pop(str(auth_id), None)


USAGE_CACHE = _UsageCache()


def _refresh_lock_for(auth_id: str) -> threading.Lock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(auth_id)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[auth_id] = lock
        return lock


def is_antigravity_subscription_base(url: str) -> bool:
    """Return True when url points to LlamaVoyage's Antigravity Cloud Code provider."""
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/").lower()
    if host not in {"daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com"}:
        return False
    return (
        path == "/antigravity"
        or path.startswith("/antigravity/")
        or path.startswith("/v1internal:")
    )


def platform_user_agent() -> str:
    from src.antigravity_releases import resolve_antigravity_cli_version

    cli_version = resolve_antigravity_cli_version(fallback=_ANTIGRAVITY_USER_AGENT_VERSION)
    sys_name = platform.system().lower() or "linux"
    if sys_name == "darwin":
        os_type = "darwin"
    elif sys_name == "windows":
        os_type = "windows"
    else:
        os_type = "linux"
    arch = platform.machine().lower() or "amd64"
    if arch in {"x86_64", "amd64"}:
        arch = "amd64"
    elif arch in {"aarch64", "arm64"}:
        arch = "arm64"
    return (
        f"antigravity/cli/{cli_version} "
        f"(aidev_client; os_type={os_type}; arch={arch}; cl=964361259; auth_method=consumer)"
    )


def remember_project_id_for_token(access_token: Optional[str], project_id: Optional[str]) -> None:
    tok = (access_token or "").strip()
    pid = (project_id or "").strip()
    if not tok or not pid:
        return
    fp = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:24]
    with _PROJECT_BY_TOKEN_LOCK:
        _PROJECT_BY_TOKEN_FP[fp] = pid


def cached_project_id_for_token(access_token: Optional[str]) -> str:
    tok = (access_token or "").strip()
    if not tok:
        return ""
    fp = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:24]
    with _PROJECT_BY_TOKEN_LOCK:
        return _PROJECT_BY_TOKEN_FP.get(fp, "")


def antigravity_headers(access_token: Optional[str], *, project_id: Optional[str] = None) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": platform_user_agent(),
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    resolved_pid = (project_id or "").strip() or cached_project_id_for_token(access_token)
    if resolved_pid:
        headers[ANTIGRAVITY_PROJECT_HEADER] = resolved_pid
    return headers


def normalize_account_label(raw: Optional[str]) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch >= " " and ch != "\x7f").strip()
    if len(cleaned) > ANTIGRAVITY_ACCOUNT_LABEL_MAX_LENGTH:
        raise ValueError(
            f"Account label must be {ANTIGRAVITY_ACCOUNT_LABEL_MAX_LENGTH} characters or fewer."
        )
    return cleaned


def endpoint_name_for_label(label: Optional[str]) -> str:
    cleaned = normalize_account_label(label)
    return f"Antigravity · {cleaned}" if cleaned else ANTIGRAVITY_SUBSCRIPTION_LEGACY_NAME


def account_label_from_name(name: Optional[str], fallback: str = "") -> str:
    raw = str(name or "").strip()
    if not raw or raw == ANTIGRAVITY_SUBSCRIPTION_LEGACY_NAME:
        return fallback
    for prefix in ("Antigravity · ", "Antigravity - ", "Antigravity Subscription · "):
        if raw.startswith(prefix):
            return raw[len(prefix):].strip() or fallback
    return raw


def labels_conflict(a: Optional[str], b: Optional[str]) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def generate_oauth_pkce() -> Tuple[str, str, str]:
    """Return (state, pkce_verifier, pkce_challenge)."""
    state = base64.urlsafe_b64encode(secrets.token_bytes(16)).decode("ascii").rstrip("=")
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return state, verifier, challenge


def _require_oauth_client_config() -> Tuple[str, str]:
    client_id = (os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip() or ANTIGRAVITY_OAUTH_CLIENT_ID).strip()
    client_secret = (os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip() or ANTIGRAVITY_OAUTH_CLIENT_SECRET).strip()
    if not client_id or not client_secret:
        raise AntigravitySubscriptionError(
            "Google Antigravity OAuth client is not configured. Set ANTIGRAVITY_OAUTH_CLIENT_ID and ANTIGRAVITY_OAUTH_CLIENT_SECRET in .env."
        )
    return client_id, client_secret


def build_authorization_url(state: str, pkce_challenge: str) -> str:
    client_id, _ = _require_oauth_client_config()
    params = {
        "client_id": client_id,
        "redirect_uri": ANTIGRAVITY_OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(ANTIGRAVITY_OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": pkce_challenge,
        "code_challenge_method": "S256",
    }
    return f"{ANTIGRAVITY_OAUTH_AUTH_URL}?{urlencode(params)}"


def parse_authorization_input(raw_input: str) -> Tuple[str, str]:
    """Extract (code, state) from a redirected callback URL, query string, or code#state."""
    value = str(raw_input or "").strip()
    if not value:
        return "", ""
    if "://" in value:
        parsed = urlparse(value)
        qs = parse_qs(parsed.query)
        return (qs.get("code") or [""])[0].strip(), (qs.get("state") or [""])[0].strip()
    if "#" in value and "code=" not in value:
        code, state = value.split("#", 1)
        return code.strip(), state.strip()
    if "code=" in value:
        qs = parse_qs(value.lstrip("?"))
        return (qs.get("code") or [""])[0].strip(), (qs.get("state") or [""])[0].strip()
    return value, ""


class LocalOAuthCallbackListener:
    """Ephemeral 127.0.0.1:51121 listener for one-click localhost/LlamaTray OAuth."""

    def __init__(self, expected_state: str, redirect_uri: str = ANTIGRAVITY_OAUTH_REDIRECT_URI):
        self.expected_state = expected_state
        parsed = urlparse(redirect_uri)
        self.port = parsed.port or 51121
        self.path = parsed.path or "/oauth-callback"
        self._lock = threading.Lock()
        self._result: Optional[Tuple[str, str]] = None
        self._error: Optional[str] = None
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path != parent.path:
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query)
                err = (qs.get("error") or [""])[0]
                code = (qs.get("code") or [""])[0]
                state = (qs.get("state") or [""])[0]
                if err:
                    parent._set_error(f"Google OAuth error: {err}")
                    self._reply_html(400, "Authentication failed", f"OAuth error: {html_lib.escape(err)}")
                    return
                if not code:
                    parent._set_error("No authorization code received.")
                    self._reply_html(400, "Authentication failed", "No authorization code received.")
                    return
                if state != parent.expected_state:
                    parent._set_error("OAuth state mismatch.")
                    self._reply_html(400, "Authentication failed", "OAuth state mismatch.")
                    return
                parent._set_result(code, state)
                self._reply_html(
                    200,
                    "Connected to LlamaVoyage",
                    "Google Antigravity authorization succeeded. You can close this tab and return to LlamaVoyage.",
                )

            def _reply_html(self, status: int, title: str, message: str):
                body = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    f"<title>{html_lib.escape(title)}</title>"
                    "<style>body{font-family:system-ui,sans-serif;background:#0d0e15;color:#e2e4ed;"
                    "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}"
                    ".card{background:#141622;border:1px solid #23263b;border-radius:14px;padding:24px 28px;max-width:440px}"
                    "h1{font-size:18px;margin:0 0 8px;color:#7c5cf6}p{margin:0;line-height:1.5;font-size:14px}</style>"
                    f"</head><body><div class='card'><h1>{html_lib.escape(title)}</h1>"
                    f"<p>{html_lib.escape(message)}</p></div></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        try:
            self._server = HTTPServer(("127.0.0.1", self.port), _Handler)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="antigravity-oauth-callback",
                daemon=True,
            )
            self._thread.start()
            return True
        except OSError as exc:
            logger.debug("Local Antigravity callback port %s unavailable: %s", self.port, exc)
            self._server = None
            return False

    def _set_result(self, code: str, state: str) -> None:
        with self._lock:
            self._result = (code, state)

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._error = message

    def pop_outcome(self) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        with self._lock:
            return self._result, self._error

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass


def exchange_authorization_code(code: str, pkce_verifier: str, timeout: float = 20.0) -> Dict[str, Any]:
    client_id, client_secret = _require_oauth_client_config()
    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "code_verifier": pkce_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": ANTIGRAVITY_OAUTH_REDIRECT_URI,
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                ANTIGRAVITY_OAUTH_TOKEN_URL,
                data=form,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise AntigravitySubscriptionError(f"Google OAuth token exchange failed: {exc}") from exc

    if resp.status_code != 200:
        raise AntigravitySubscriptionError(
            f"Google OAuth token exchange failed (HTTP {resp.status_code})."
        )
    data = resp.json()
    access_token = str(data.get("access_token") or "").strip()
    expires_in = int(data.get("expires_in") or 0)
    if not access_token or expires_in <= 0:
        raise AntigravitySubscriptionError("Invalid Google OAuth token exchange response.")
    return {
        "access_token": access_token,
        "refresh_token": str(data.get("refresh_token") or "").strip(),
        "expires_in": expires_in,
        "expires_at_ms": int((time.time() + expires_in) * 1000),
        "token_type": str(data.get("token_type") or "Bearer"),
        "scope": str(data.get("scope") or ""),
        "id_token": str(data.get("id_token") or ""),
    }


def refresh_oauth_tokens(refresh_token: str, timeout: float = 20.0) -> Dict[str, Any]:
    rt = str(refresh_token or "").strip()
    if not rt:
        raise AntigravitySubscriptionReauthRequired(
            "Antigravity OAuth session has no refresh token. Reconnect your Google account."
        )
    client_id, client_secret = _require_oauth_client_config()
    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": rt,
        "grant_type": "refresh_token",
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                ANTIGRAVITY_OAUTH_TOKEN_URL,
                data=form,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise AntigravitySubscriptionError(f"Google OAuth token refresh failed: {exc}") from exc

    if resp.status_code in (400, 401, 403):
        raise AntigravitySubscriptionReauthRequired(
            "Google Antigravity authorization expired or was revoked. Reconnect your Google account."
        )
    if resp.status_code != 200:
        raise AntigravitySubscriptionError(
            f"Google OAuth token refresh failed (HTTP {resp.status_code})."
        )
    data = resp.json()
    access_token = str(data.get("access_token") or "").strip()
    expires_in = int(data.get("expires_in") or 0)
    if not access_token or expires_in <= 0:
        raise AntigravitySubscriptionError("Invalid Google OAuth token refresh response.")
    return {
        "access_token": access_token,
        "refresh_token": str(data.get("refresh_token") or "").strip() or rt,
        "expires_in": expires_in,
        "expires_at_ms": int((time.time() + expires_in) * 1000),
    }


def fetch_user_email(access_token: str, timeout: float = 10.0) -> str:
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(
                ANTIGRAVITY_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            email = str((resp.json() or {}).get("email") or "").strip()
            return email
    except Exception:
        pass
    return ""


def _extract_project_id(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    proj = payload.get("cloudaicompanionProject")
    if isinstance(proj, str) and proj.strip():
        return proj.strip()
    if isinstance(proj, dict):
        pid = str(proj.get("id") or "").strip()
        if pid:
            return pid
    resp = payload.get("response")
    if isinstance(resp, dict):
        return _extract_project_id(resp)
    return ""


def discover_project_id(access_token: str, timeout: float = 15.0) -> str:
    """Resolve the user's Cloud Code Assist project ID via loadCodeAssist / onboardUser."""
    headers = antigravity_headers(access_token)
    meta = {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.post(
                f"{ANTIGRAVITY_CLOUDCODE_BASE}/v1internal:loadCodeAssist",
                headers=headers,
                json={"metadata": meta},
            )
            if r.status_code == 401:
                raise AntigravitySubscriptionReauthRequired("Google access token rejected by Cloud Code.")
            if r.status_code != 200:
                raise AntigravitySubscriptionError(
                    f"loadCodeAssist failed (HTTP {r.status_code})."
                )
            data = r.json() if r.content else {}
            pid = _extract_project_id(data)
            if pid:
                return pid

            tier_id = "standard-tier"
            for tier in data.get("allowedTiers") or []:
                if isinstance(tier, dict) and tier.get("isDefault"):
                    tier_id = str(tier.get("id") or tier_id)
                    break
            onboard_body: Dict[str, Any] = {"tierId": tier_id, "metadata": meta}
            if pid:
                onboard_body["cloudaicompanionProject"] = pid
            for _ in range(6):
                ob = client.post(
                    f"{ANTIGRAVITY_CLOUDCODE_BASE}/v1internal:onboardUser",
                    headers=headers,
                    json=onboard_body,
                )
                if ob.status_code != 200:
                    break
                ob_json = ob.json() if ob.content else {}
                if ob_json.get("done"):
                    found = _extract_project_id(ob_json)
                    if found:
                        return found
                    break
                time.sleep(1.5)
    except AntigravitySubscriptionError:
        raise
    except httpx.HTTPError as exc:
        raise AntigravitySubscriptionError(f"Cloud Code project discovery failed: {exc}") from exc
    return ""


def _decode_auth_metadata(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    text = str(raw).strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {"mode": text}


def _encode_auth_metadata(
    *,
    project_id: str = "",
    expires_at_ms: int = 0,
    email: str = "",
) -> str:
    return json.dumps({
        "mode": "antigravity",
        "project_id": project_id,
        "expires_at_ms": int(expires_at_ms or 0),
        "email": email,
    })


def find_owned_auth_session(db, auth_id: str, owner: Optional[str]):
    return (
        db.query(ProviderAuthSession)
        .filter(
            ProviderAuthSession.id == auth_id,
            ProviderAuthSession.provider == ANTIGRAVITY_SUBSCRIPTION_PROVIDER,
            ProviderAuthSession.owner == owner,
        )
        .first()
    )


def resolve_runtime_credentials(
    auth_id: str,
    owner: Optional[str] = None,
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Resolve and auto-refresh an Antigravity ProviderAuthSession row."""
    aid = str(auth_id or "").strip()
    if not aid:
        raise AntigravitySubscriptionAuthNotFound("Missing Antigravity auth session ID.")

    lock = _refresh_lock_for(aid)
    with lock:
        db = SessionLocal()
        try:
            row = find_owned_auth_session(db, aid, owner)
            if row is None:
                raise AntigravitySubscriptionAuthNotFound(
                    "Antigravity subscription session was not found for this user."
                )
            meta = _decode_auth_metadata(row.auth_mode)
            expires_at_ms = int(meta.get("expires_at_ms") or 0)
            now_ms = int(time.time() * 1000)
            needs_refresh = (
                force_refresh
                or not (row.access_token or "").strip()
                or expires_at_ms <= 0
                or (now_ms + 5 * 60 * 1000) >= expires_at_ms
            )
            access_token = (row.access_token or "").strip()
            project_id = str(meta.get("project_id") or "").strip()
            email = str(meta.get("email") or "").strip()

            if needs_refresh:
                refreshed = refresh_oauth_tokens(row.refresh_token or "")
                access_token = refreshed["access_token"]
                expires_at_ms = refreshed["expires_at_ms"]
                if not project_id:
                    project_id = discover_project_id(access_token)
                row.access_token = access_token
                row.refresh_token = refreshed["refresh_token"]
                row.last_refresh = datetime.now(timezone.utc)
                row.auth_mode = _encode_auth_metadata(
                    project_id=project_id,
                    expires_at_ms=expires_at_ms,
                    email=email,
                )
                db.commit()
            elif not project_id:
                project_id = discover_project_id(access_token)
                row.auth_mode = _encode_auth_metadata(
                    project_id=project_id,
                    expires_at_ms=expires_at_ms,
                    email=email,
                )
                db.commit()

            remember_project_id_for_token(access_token, project_id)
            return {
                "provider": ANTIGRAVITY_SUBSCRIPTION_PROVIDER,
                "base_url": (row.base_url or DEFAULT_ANTIGRAVITY_SUBSCRIPTION_BASE_URL).rstrip("/"),
                "api_key": access_token,
                "auth_mode": "antigravity",
                "project_id": project_id,
                "email": email,
            }
        finally:
            db.close()


def _model_family(model_id: str) -> str:
    lower = model_id.lower()
    if "claude" in lower:
        return "claude"
    if "gemini" in lower:
        return "gemini"
    if "gpt" in lower or "openai" in lower:
        return "gpt"
    return "unknown"


def _is_supported_model(model_id: str, *, has_display_name: bool = False) -> bool:
    lower = model_id.lower().strip()
    if not lower or lower.startswith("tab_"):
        return False
    if any(lower == p or lower.startswith(p + "-") for p in _REMOVED_MODEL_PREFIXES):
        return False
    if has_display_name:
        return True
    return _model_family(lower) in {"claude", "gemini", "gpt"}


def _sort_models(model_ids: List[str]) -> List[str]:
    def _rank(mid: str) -> Tuple[int, str]:
        low = mid.lower()
        for idx, prefix in enumerate(_PRIORITY_PREFIXES):
            if low.startswith(prefix):
                return (idx, low)
        return (len(_PRIORITY_PREFIXES), low)

    return sorted(set(model_ids), key=_rank)


def fetch_available_models_payload(
    access_token: str,
    timeout: float = 12.0,
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    token_fp = hashlib.sha256((access_token or "").encode("utf-8")).hexdigest()[:16]
    with _MODELS_CACHE_LOCK:
        cached = _MODELS_CACHE.get(token_fp)
        if not force_refresh and cached and (time.monotonic() - cached["at"]) < _MODELS_CACHE_TTL_SECONDS:
            return cached["data"]

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                f"{ANTIGRAVITY_CLOUDCODE_BASE}/v1internal:fetchAvailableModels",
                headers=antigravity_headers(access_token),
                json={},
            )
    except httpx.HTTPError as exc:
        raise AntigravitySubscriptionError(f"Failed to fetch Antigravity models: {exc}") from exc

    if resp.status_code in (401, 403):
        raise AntigravitySubscriptionReauthRequired(
            "Antigravity authorization expired or lacks access. Reconnect your Google account."
        )
    if resp.status_code == 429:
        raise AntigravitySubscriptionRateLimited("Antigravity API rate-limited.")
    if resp.status_code != 200:
        raise AntigravitySubscriptionError(
            f"Antigravity model discovery failed (HTTP {resp.status_code})."
        )
    payload = resp.json() if resp.content else {}
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE[token_fp] = {"at": time.monotonic(), "data": payload}
    return payload


_ANTIGRAVITY_THINKING_EFFORT_BUDGETS = {
    "low": 4096,
    "medium": 10001,
    "high": 24576,
    "xhigh": 32768,
}


def _infer_antigravity_model_metadata(
    slug: str,
    *,
    display_name: str = "",
) -> Optional[Dict[str, Any]]:
    """Build reasoning-effort metadata for a Gemini/Claude Antigravity slug."""
    key = str(slug or "").strip()
    low = key.lower()
    if not low or ("gemini" not in low and "claude" not in low):
        return None
    if "flash-image" in low or "nano-banana" in low or low.startswith("tab_"):
        return None

    if low.endswith("-xhigh"):
        default_level = "xhigh"
    elif low.endswith("-high"):
        default_level = "high"
    elif low.endswith("-medium"):
        default_level = "medium"
    elif low.endswith("-low"):
        default_level = "low"
    else:
        default_level = "medium"

    if "flash" in low or "2.5" in low:
        levels = ["none", "low", "medium", "high"]
    elif "neon" in low or "hydrogen" in low or low.endswith("-xhigh"):
        levels = ["low", "medium", "high", "xhigh"]
    else:
        levels = ["low", "medium", "high"]

    return {
        "default_reasoning_level": default_level,
        "supported_reasoning_levels": levels,
        "display_name": display_name or key,
    }


def fetch_available_models(access_token: str, timeout: float = 12.0) -> List[str]:
    from src.antigravity_releases import extract_catalog_model_limits

    payload = fetch_available_models_payload(access_token, timeout=timeout)
    models_map = payload.get("models") or {}
    has_display_names = any(
        isinstance(v, dict) and str(v.get("displayName") or "").strip()
        for v in models_map.values()
    )
    supported: List[str] = []
    for mid, raw_info in models_map.items():
        if not isinstance(mid, str):
            continue
        info = raw_info if isinstance(raw_info, dict) else {}
        if info.get("isInternal"):
            continue
        display_name = str(info.get("displayName") or "").strip()
        if has_display_names and not display_name:
            continue
        if not _is_supported_model(mid, has_display_name=bool(display_name)):
            continue
        supported.append(mid)
        limits = extract_catalog_model_limits(info)
        meta = _infer_antigravity_model_metadata(mid, display_name=display_name or mid)
        if meta or limits:
            entry = dict(meta) if meta else {"display_name": display_name or mid}
            entry.update(limits)
            ANTIGRAVITY_MODEL_CATALOG_CACHE[mid] = entry
    return _sort_models(supported)


def get_antigravity_model_metadata(slug: str) -> Optional[Dict[str, Any]]:
    key = str(slug or "").strip()
    if not key:
        return None
    cached = ANTIGRAVITY_MODEL_CATALOG_CACHE.get(key)
    if cached:
        return dict(cached)
    return _infer_antigravity_model_metadata(key)


def get_account_usage(
    auth_id: str,
    owner: Optional[str] = None,
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Return normalized Antigravity quota telemetry for one ProviderAuthSession."""
    db = SessionLocal()
    try:
        row = find_owned_auth_session(db, auth_id, owner)
        if row is None:
            raise AntigravitySubscriptionAuthNotFound(
                "Antigravity account was not found for this user."
            )
        meta = _decode_auth_metadata(row.auth_mode)
        email = str(meta.get("email") or "").strip()
    finally:
        db.close()

    if not force_refresh:
        cached = USAGE_CACHE.get(auth_id)
        if cached is not None:
            cached["cached"] = True
            return cached

    try:
        creds = resolve_runtime_credentials(auth_id, owner=owner)
        payload = fetch_available_models_payload(creds["api_key"], force_refresh=True)
    except AntigravitySubscriptionReauthRequired as exc:
        raise AntigravityUsageUnavailable("reauth", str(exc), status_code=401) from exc
    except AntigravitySubscriptionRateLimited as exc:
        raise AntigravityUsageUnavailable("rate_limited", str(exc), status_code=429) from exc
    except AntigravitySubscriptionError as exc:
        raise AntigravityUsageUnavailable("upstream", str(exc), status_code=502) from exc

    models_map = payload.get("models") or {}
    limits: List[Dict[str, Any]] = []
    now_epoch = time.time()
    for mid in _sort_models([k for k in models_map.keys() if _is_supported_model(k)]):
        qi = (models_map.get(mid) or {}).get("quotaInfo") or {}
        if not isinstance(qi, dict) or not qi:
            continue
        rem = qi.get("remainingFraction")
        try:
            remaining_pct = round(max(0.0, min(1.0, float(rem))) * 100.0, 1) if rem is not None else None
        except (TypeError, ValueError):
            remaining_pct = None
        used_pct = round(100.0 - remaining_pct, 1) if remaining_pct is not None else None
        reset_time = str(qi.get("resetTime") or "").strip()
        reset_after = None
        if reset_time:
            try:
                dt = datetime.fromisoformat(reset_time.replace("Z", "+00:00"))
                reset_after = max(0, int(dt.timestamp() - now_epoch))
            except ValueError:
                reset_after = None
        limits.append({
            "limit_id": mid,
            "limit_name": mid,
            "model_slug": mid,
            "allowed": remaining_pct is None or remaining_pct > 0,
            "limit_reached": remaining_pct is not None and remaining_pct <= 0,
            "windows": [
                {
                    "kind": "quota",
                    "name": "Quota",
                    "used_percent": used_pct,
                    "remaining_percent": remaining_pct,
                    "resets_at": reset_time or None,
                    "reset_after_seconds": reset_after,
                    "exhausted": remaining_pct is not None and remaining_pct <= 0,
                }
            ],
        })

    normalized = {
        "auth_id": auth_id,
        "account_id": email or auth_id,
        "plan_type": "antigravity",
        "ordinary_usage_allowed": True,
        "rate_limit_reached_type": None,
        "limits": limits,
        "fetched_at": int(time.time()),
        "cached": False,
    }
    USAGE_CACHE.set(auth_id, normalized)
    return normalized


def to_http_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, AntigravitySubscriptionRateLimited):
        return HTTPException(429, str(exc))
    if isinstance(exc, (AntigravitySubscriptionReauthRequired, AntigravitySubscriptionAuthNotFound)):
        return HTTPException(401, str(exc))
    if isinstance(exc, (AntigravitySubscriptionError, ValueError)):
        return HTTPException(502 if isinstance(exc, AntigravitySubscriptionError) else 400, str(exc))
    return HTTPException(500, str(exc))


# ── Cloud Code Assist request / response translation ───────────────────────────

_MAX_OUTPUT_LIMITS = (
    ("gemini-4-", 262144),
    ("claude-opus-5-5", 128000),
    ("claude-sonnet-5-5", 128000),
    ("claude-opus-4-6", 128000),
    ("flash-lite", 32768),
    ("flash-image", 32768),
    ("3.1-pro-low", 32768),
    ("2.5-", 32768),
)


def _max_allowed_output_tokens(model: str) -> int:
    meta = get_antigravity_model_metadata(model) or {}
    advertised = meta.get("max_output_tokens")
    if isinstance(advertised, int) and advertised > 0:
        return advertised
    low = (model or "").lower().strip()
    for needle, ceiling in _MAX_OUTPUT_LIMITS:
        if needle in low:
            return ceiling
    return 65536


def _model_encodes_thinking_level(model: str) -> bool:
    low = (model or "").lower().strip()
    return any(
        tag in low
        for tag in ("-low", "-medium", "-high", "-xhigh", "-extra-low", "-agent", "-thinking")
    )


def convert_schema_to_gemini(schema: Any) -> Optional[Dict[str, Any]]:
    """Convert an OpenAI JSON Schema node into Gemini uppercase parameter schema."""
    if not isinstance(schema, dict):
        return None
    out: Dict[str, Any] = {}
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if non_null else "string"
    if isinstance(raw_type, str) and raw_type.strip():
        out["type"] = raw_type.strip().upper()

    if isinstance(schema.get("description"), str) and schema["description"]:
        out["description"] = schema["description"]
    if isinstance(schema.get("required"), list):
        req = [str(r) for r in schema["required"] if isinstance(r, str)]
        if req:
            out["required"] = req
    if isinstance(schema.get("enum"), list):
        enum_vals = [str(v) for v in schema["enum"] if isinstance(v, (str, int, float, bool))]
        if enum_vals:
            out["enum"] = enum_vals
    if isinstance(schema.get("properties"), dict):
        props = {}
        for k, v in schema["properties"].items():
            conv = convert_schema_to_gemini(v)
            if conv is not None:
                props[k] = conv
        out["properties"] = props
        out.setdefault("type", "OBJECT")
    if isinstance(schema.get("items"), dict):
        conv_items = convert_schema_to_gemini(schema["items"])
        if conv_items is not None:
            out["items"] = conv_items
        out.setdefault("type", "ARRAY")
    return out


def _convert_content_parts(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        return []
    parts: List[Dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "text":
            txt = item.get("text") or ""
            if txt:
                parts.append({"text": str(txt)})
        elif itype == "image_url":
            img = item.get("image_url") or {}
            url = str(img.get("url") or "")
            if url.startswith("data:") and "," in url:
                header, b64 = url.split(",", 1)
                meta = header[5:]
                mime = meta.split(";", 1)[0].strip() if ";" in meta else (meta.strip() or "image/png")
                parts.append({"inlineData": {"mimeType": mime or "image/png", "data": b64}})
    return parts


def _split_tool_call_id(raw_id: Optional[str]) -> Tuple[str, str]:
    val = str(raw_id or "").strip()
    if "|" in val:
        base, sig = val.split("|", 1)
        return base.strip(), sig.strip()
    return val, ""


def _build_thinking_config(
    model: str,
    *,
    thinking_mode: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    low = (model or "").lower()
    if "gpt-oss" in low:
        return None
    mode = (thinking_mode or "").strip().lower()
    effort = (reasoning_effort or "").strip().lower()
    is_flash_lite = "flash-lite" in low
    is_claude = "claude" in low
    is_gemini3 = "gemini-3" in low

    if mode == "off" or effort in {"none", "off"}:
        if is_flash_lite:
            return {"thinkingLevel": "THINKING_LEVEL_UNSPECIFIED", "includeThoughts": False}
        return {"thinkingBudget": 0, "includeThoughts": False}

    cfg: Dict[str, Any] = {"includeThoughts": True}
    if effort in _ANTIGRAVITY_THINKING_EFFORT_BUDGETS:
        if is_gemini3 and not is_claude and effort in {"low", "medium", "high"}:
            cfg["thinkingLevel"] = effort.upper()
        else:
            cfg["thinkingBudget"] = _ANTIGRAVITY_THINKING_EFFORT_BUDGETS[effort]
        return cfg

    # Models that encode -low/-medium/-high/-xhigh in their slug carry their own
    # upstream thinkingLevel tier; keep thinking enabled without clamping budget.
    if _model_encodes_thinking_level(model):
        return cfg

    cfg["thinkingBudget"] = 10001
    return cfg


def build_antigravity_payload(
    model: str,
    messages: List[Dict[str, Any]],
    project_id: str = "",
    *,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    thinking_mode: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Dict[str, Any]:
    """Translate OpenAI chat messages/tools into a Cloud Code v1internal payload."""
    tool_call_names: Dict[str, str] = {}
    for msg in messages:
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                tc_id, _ = _split_tool_call_id(tc.get("id"))
                fn_name = ((tc.get("function") or {}).get("name") or "").strip()
                if tc_id and fn_name:
                    tool_call_names[tc_id] = fn_name

    system_parts: List[Dict[str, str]] = [
        {"text": "You are Antigravity, an AI assistant designed by Google DeepMind."}
    ]
    contents: List[Dict[str, Any]] = []
    pending_tool_parts: List[Dict[str, Any]] = []

    def _flush_tools():
        nonlocal pending_tool_parts
        if pending_tool_parts:
            contents.append({"role": "user", "parts": pending_tool_parts})
            pending_tool_parts = []

    for msg in messages:
        role = str(msg.get("role") or "user").lower()
        if role != "tool":
            _flush_tools()

        if role == "system":
            for p in _convert_content_parts(msg.get("content")):
                if p.get("text"):
                    system_parts.append({"text": p["text"]})
            continue

        if role == "tool":
            tc_id, _ = _split_tool_call_id(msg.get("tool_call_id"))
            fn_name = str(msg.get("name") or tool_call_names.get(tc_id) or "tool").strip()
            raw_out = msg.get("content")
            if isinstance(raw_out, list):
                raw_out = "\n".join(
                    str(x.get("text") or "")
                    for x in raw_out
                    if isinstance(x, dict) and x.get("text")
                )
            part: Dict[str, Any] = {
                "functionResponse": {
                    "name": fn_name,
                    "response": {"output": str(raw_out or "")},
                }
            }
            if tc_id:
                part["functionResponse"]["id"] = tc_id
            pending_tool_parts.append(part)
            continue

        gem_role = "model" if role == "assistant" else "user"
        parts = _convert_content_parts(msg.get("content"))
        if gem_role == "model":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "").strip()
                if not fn_name:
                    continue
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    args_obj = raw_args
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        parsed = json.loads(raw_args)
                        args_obj = parsed if isinstance(parsed, dict) else {"value": parsed}
                    except json.JSONDecodeError:
                        args_obj = {}
                else:
                    args_obj = {}
                tc_id, sig = _split_tool_call_id(tc.get("id"))
                if not tc_id:
                    tc_id = f"toolu_{uuid.uuid4().hex[:16]}"
                fc_part: Dict[str, Any] = {
                    "functionCall": {
                        "id": tc_id,
                        "name": fn_name,
                        "args": args_obj,
                    }
                }
                if sig:
                    fc_part["thoughtSignature"] = sig
                parts.append(fc_part)

        if parts:
            contents.append({"role": gem_role, "parts": parts})

    _flush_tools()

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

    gen_cfg: Dict[str, Any] = {}
    if temperature is not None and temperature >= 0:
        gen_cfg["temperature"] = float(temperature)

    max_ceiling = _max_allowed_output_tokens(model)
    effective_max = int(max_tokens or 0)
    if effective_max > 0:
        gen_cfg["maxOutputTokens"] = min(effective_max, max_ceiling)

    thinking_cfg = _build_thinking_config(
        model,
        thinking_mode=thinking_mode,
        reasoning_effort=reasoning_effort,
    )
    if thinking_cfg:
        gen_cfg["thinkingConfig"] = thinking_cfg
        budget = thinking_cfg.get("thinkingBudget")
        if "claude" in (model or "").lower() and isinstance(budget, int) and budget > 0:
            if budget >= max_ceiling:
                thinking_cfg["thinkingBudget"] = max_ceiling - 1
            cur_max = int(gen_cfg.get("maxOutputTokens") or 0)
            if cur_max <= thinking_cfg["thinkingBudget"]:
                gen_cfg["maxOutputTokens"] = min(thinking_cfg["thinkingBudget"] * 2, max_ceiling)

    gemini_tools: List[Dict[str, Any]] = []
    if tools:
        decls = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            params = convert_schema_to_gemini(fn.get("parameters") or fn.get("input_schema") or {"type": "object"})
            if params is None:
                params = {"type": "OBJECT"}
            decls.append({
                "name": name[:64],
                "description": str(fn.get("description") or ""),
                "parameters": params,
            })
        if decls:
            gemini_tools.append({"functionDeclarations": decls})

    first_user_text = ""
    for c in contents:
        if c.get("role") == "user":
            first_user_text = "\n".join(p["text"] for p in c.get("parts") or [] if p.get("text"))
            if first_user_text:
                break
    session_id = (
        hashlib.sha256(first_user_text.encode("utf-8")).hexdigest()[:32]
        if first_user_text
        else uuid.uuid4().hex
    )

    internal_req: Dict[str, Any] = {
        "contents": contents,
        "systemInstruction": {"role": "user", "parts": system_parts},
        "sessionId": session_id,
    }
    if gen_cfg:
        internal_req["generationConfig"] = gen_cfg
    if gemini_tools:
        internal_req["tools"] = gemini_tools

    payload: Dict[str, Any] = {
        "model": model,
        "userAgent": "antigravity",
        "requestType": "agent",
        "requestId": f"agent/{uuid.uuid4()}/{int(time.time() * 1000)}/{uuid.uuid4()}/1",
        "request": internal_req,
    }
    if project_id:
        payload["project"] = project_id
    return payload


def parse_antigravity_sse_event(raw_json: str) -> Dict[str, Any]:
    """Parse one unwrapped Cloud Code SSE `data:` JSON line."""
    parsed = json.loads(raw_json)
    if isinstance(parsed, dict) and isinstance(parsed.get("response"), dict):
        inner = parsed["response"]
        merged = {k: v for k, v in parsed.items() if k != "response"}
        merged.update(inner)
    else:
        merged = parsed if isinstance(parsed, dict) else {}

    out: Dict[str, Any] = {
        "texts": [],
        "thoughts": [],
        "tool_calls": [],
        "model": str(merged.get("modelVersion") or "").strip(),
        "input_tokens": 0,
        "output_tokens": 0,
    }
    um = merged.get("usageMetadata")
    if isinstance(um, dict):
        out["input_tokens"] = int(um.get("promptTokenCount") or 0)
        out["output_tokens"] = int(um.get("candidatesTokenCount") or 0)

    for cand in merged.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content") or {}
        parts = content.get("parts") if isinstance(content, dict) else None
        if not parts:
            parts = cand.get("parts") or []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                txt = part.get("text")
                if isinstance(txt, str) and txt:
                    out["thoughts"].append(txt)
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                out["texts"].append(txt)
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                name = str(fc.get("name") or "").strip()
                if not name:
                    continue
                args = fc.get("args")
                if isinstance(args, str):
                    args_str = args
                elif isinstance(args, dict):
                    args_str = json.dumps(args)
                else:
                    args_str = "{}"
                tc_id = str(fc.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:16]}"
                sig = str(part.get("thoughtSignature") or part.get("thought_signature") or "").strip()
                if sig and "|" not in tc_id:
                    tc_id = f"{tc_id}|{sig}"
                out["tool_calls"].append({
                    "id": tc_id,
                    "name": name,
                    "arguments": args_str,
                })
    return out


async def generate_antigravity_image(
    url: str,
    token: str,
    model_id: str,
    prompt: str,
    *,
    input_image_bytes: Optional[bytes] = None,
    input_mime: str = "image/png",
    timeout: float = 90.0,
) -> bytes:
    """Generate or edit an image via Antigravity Cloud Code v1internal:generateContent."""
    import base64
    import httpx

    pid = cached_project_id_for_token(token) or ""
    headers = antigravity_headers(token, project_id=pid)
    base = ANTIGRAVITY_CLOUDCODE_BASE
    raw_url = str(url or "").strip()
    if raw_url:
        parsed = urlparse(raw_url)
        if parsed.scheme and parsed.netloc and "cloudcode-pa.googleapis.com" in parsed.netloc:
            base = f"{parsed.scheme}://{parsed.netloc}"
    endpoint = f"{base}/v1internal:generateContent"

    parts: List[Dict[str, Any]] = []
    if input_image_bytes:
        parts.append({
            "inlineData": {
                "mimeType": input_mime or "image/png",
                "data": base64.b64encode(input_image_bytes).decode("ascii"),
            }
        })
    parts.append({"text": prompt})

    payload: Dict[str, Any] = {
        "model": model_id,
        "userAgent": "antigravity",
        "requestType": "agent",
        "requestId": f"agent-{uuid.uuid4().hex}",
        "request": {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
        },
    }
    if pid:
        payload["project"] = pid

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
    if resp.status_code != 200:
        detail = ""
        try:
            err_obj = resp.json().get("error") or {}
            detail = err_obj.get("message") or resp.text[:300]
        except Exception:
            detail = resp.text[:300]
        raise ValueError(f"Antigravity image error ({resp.status_code}): {detail}")

    data = resp.json()
    inner = data.get("response") if isinstance(data.get("response"), dict) else data
    cands = inner.get("candidates") or []
    cand_parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    for part in cand_parts:
        if isinstance(part, dict) and isinstance(part.get("inlineData"), dict):
            b64 = part["inlineData"].get("data") or ""
            if b64:
                return base64.b64decode(b64)
    text_fallback = " ".join(
        str(p.get("text") or "").strip()
        for p in cand_parts
        if isinstance(p, dict) and p.get("text")
    ).strip()
    raise ValueError(text_fallback or f"Model '{model_id}' returned no image.")
