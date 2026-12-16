"""Google Antigravity Subscription OAuth routes, provisioning, and quota telemetry."""

import hmac
import json
import logging
import threading
import uuid
from typing import Any, Dict, Optional

from fastapi import Form, HTTPException, Request, Response

from core.database import ModelEndpoint, ProviderAuthSession, SessionLocal, utcnow_naive
from core.middleware import require_admin
from routes.device_flow import (
    DeviceFlowPoll,
    DeviceFlowStart,
    PendingDeviceFlowStore,
    create_device_flow_router,
)
from src import antigravity_subscription
from src.auth_helpers import effective_user, get_current_user

logger = logging.getLogger(__name__)

_DEVICE_FLOW_STORE = PendingDeviceFlowStore()
_PROVIDER = antigravity_subscription.ANTIGRAVITY_SUBSCRIPTION_PROVIDER
_LISTENERS_LOCK = threading.Lock()
_LISTENERS_BY_STATE: Dict[str, antigravity_subscription.LocalOAuthCallbackListener] = {}
_COMPLETED_BY_STATE: Dict[str, Dict[str, Any]] = {}


def _owner_antigravity_auths(db, owner: Optional[str]):
    return (
        db.query(ProviderAuthSession)
        .filter(
            ProviderAuthSession.provider == _PROVIDER,
            ProviderAuthSession.owner == owner,
        )
        .order_by(ProviderAuthSession.created_at)
        .all()
    )


def _endpoints_for_auth(db, auth_id: str):
    return db.query(ModelEndpoint).filter(ModelEndpoint.provider_auth_id == auth_id).all()


def _display_label(auth, ep) -> str:
    label = antigravity_subscription.account_label_from_name(getattr(auth, "label", None))
    if not label and ep is not None:
        label = antigravity_subscription.account_label_from_name(getattr(ep, "name", None))
    return label


def _assert_label_available(
    db,
    owner: Optional[str],
    label: str,
    *,
    exclude_auth_id: Optional[str] = None,
) -> None:
    if not label:
        return
    for auth in _owner_antigravity_auths(db, owner):
        if exclude_auth_id and auth.id == exclude_auth_id:
            continue
        existing = _display_label(auth, None)
        if not existing:
            for ep in _endpoints_for_auth(db, auth.id):
                existing = _display_label(auth, ep)
                if existing:
                    break
        if antigravity_subscription.labels_conflict(existing, label):
            raise ValueError(f"An Antigravity account labelled '{label}' is already connected.")


def _default_new_label(db, owner: Optional[str], email: str = "") -> str:
    existing = _owner_antigravity_auths(db, owner)
    if not existing and not email:
        return ""
    if email:
        candidate = antigravity_subscription.normalize_account_label(email.split("@", 1)[0][:40])
    else:
        candidate = ""
    taken = set()
    for auth in existing:
        label = _display_label(auth, None)
        if not label:
            for ep in _endpoints_for_auth(db, auth.id):
                label = _display_label(auth, ep)
                if label:
                    break
        if label:
            taken.add(label.casefold())
    if candidate and candidate.casefold() not in taken:
        return candidate
    if not existing:
        return ""
    n = len(existing) + 1
    while f"account {n}".casefold() in taken:
        n += 1
    return f"account {n}"


def _new_id(db, model_cls) -> str:
    for _ in range(8):
        candidate = str(uuid.uuid4())[:8]
        if db.query(model_cls).filter(model_cls.id == candidate).first() is None:
            return candidate
    return uuid.uuid4().hex[:12]


def _stop_listener_for_state(state: Optional[str]) -> None:
    if not state:
        return
    with _LISTENERS_LOCK:
        listener = _LISTENERS_BY_STATE.pop(state, None)
    if listener is not None:
        listener.stop()


def _stop_all_listeners() -> None:
    with _LISTENERS_LOCK:
        listeners = list(_LISTENERS_BY_STATE.values())
        _LISTENERS_BY_STATE.clear()
        _COMPLETED_BY_STATE.clear()
    for listener in listeners:
        listener.stop()


def _provision_endpoint(
    tokens: Dict[str, Any],
    owner: Optional[str],
    *,
    label: str = "",
    reconnect_auth_id: Optional[str] = None,
    reconnect_endpoint_id: Optional[str] = None,
) -> Dict[str, Any]:
    access_token = str(tokens.get("access_token") or "").strip()
    refresh_token = str(tokens.get("refresh_token") or "").strip()
    if not access_token:
        raise ValueError("Google OAuth response was missing access_token.")

    base = antigravity_subscription.DEFAULT_ANTIGRAVITY_SUBSCRIPTION_BASE_URL
    project_id = antigravity_subscription.discover_project_id(access_token)
    email = antigravity_subscription.fetch_user_email(access_token)
    models = antigravity_subscription.fetch_available_models(access_token)
    if not models:
        raise ValueError(
            "Google Antigravity connected, but no usable models were discovered for this account."
        )
    label = antigravity_subscription.normalize_account_label(label)

    db = SessionLocal()
    try:
        auth = None
        if reconnect_auth_id:
            auth = antigravity_subscription.find_owned_auth_session(db, reconnect_auth_id, owner)
            if auth is None:
                raise antigravity_subscription.AntigravitySubscriptionAuthNotFound(
                    "The Antigravity subscription being reconnected no longer exists for this user."
                )
            existing_meta = antigravity_subscription._decode_auth_metadata(auth.auth_mode)
            if not refresh_token:
                refresh_token = (auth.refresh_token or "").strip()
            if not refresh_token:
                raise ValueError("Google OAuth response was missing refresh_token.")
            if not project_id:
                project_id = str(existing_meta.get("project_id") or "").strip()
            if not email:
                email = str(existing_meta.get("email") or "").strip()

            auth.access_token = access_token
            auth.refresh_token = refresh_token
            auth.base_url = base
            auth.last_refresh = utcnow_naive()
            auth.auth_mode = antigravity_subscription._encode_auth_metadata(
                project_id=project_id,
                expires_at_ms=int(tokens.get("expires_at_ms") or 0),
                email=email,
            )
            if label:
                _assert_label_available(db, owner, label, exclude_auth_id=auth.id)
                auth.label = antigravity_subscription.endpoint_name_for_label(label)
        else:
            if not refresh_token:
                raise ValueError("Google OAuth response was missing refresh_token. Please retry sign-in.")
            if label:
                _assert_label_available(db, owner, label)
            else:
                label = _default_new_label(db, owner, email=email)
            auth = ProviderAuthSession(
                id=_new_id(db, ProviderAuthSession),
                provider=_PROVIDER,
                owner=owner,
                label=antigravity_subscription.endpoint_name_for_label(label),
                base_url=base,
                access_token=access_token,
                refresh_token=refresh_token,
                last_refresh=utcnow_naive(),
                auth_mode=antigravity_subscription._encode_auth_metadata(
                    project_id=project_id,
                    expires_at_ms=int(tokens.get("expires_at_ms") or 0),
                    email=email,
                ),
            )
            db.add(auth)
            db.flush()

        ep = None
        if reconnect_endpoint_id:
            ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == reconnect_endpoint_id).first()
            if ep is None or (ep.owner or None) != (owner or None) or ep.provider_auth_id != auth.id:
                raise antigravity_subscription.AntigravitySubscriptionAuthNotFound(
                    "The Antigravity endpoint being reconnected does not belong to this account."
                )
        elif reconnect_auth_id:
            eps = _endpoints_for_auth(db, auth.id)
            ep = eps[0] if eps else None

        if ep is None:
            ep = ModelEndpoint(
                id=_new_id(db, ModelEndpoint),
                name=antigravity_subscription.endpoint_name_for_label(label),
                base_url=base,
                model_type="llm",
                endpoint_kind="api",
                owner=owner,
            )
            db.add(ep)
        elif label:
            ep.name = antigravity_subscription.endpoint_name_for_label(label)

        ep.base_url = base
        ep.api_key = None
        ep.provider_auth_id = auth.id
        ep.is_enabled = True
        ep.supports_tools = True
        ep.model_type = "llm"
        ep.endpoint_kind = "api"
        ep.model_refresh_mode = "manual"
        ep.cached_models = json.dumps(models)
        db.commit()

        result = {
            "id": ep.id,
            "name": ep.name,
            "base_url": ep.base_url,
            "models": models,
            "provider_auth_id": auth.id,
            "account_label": _display_label(auth, ep),
            "reconnected": bool(reconnect_auth_id),
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    try:
        antigravity_subscription.USAGE_CACHE.invalidate(result["provider_auth_id"])
    except Exception:
        pass
    try:
        import routes.model_routes as model_routes
        model_routes._invalidate_models_cache()
    except Exception:
        pass
    return result


def _form_value(form, key: str) -> Optional[str]:
    val = form.get(key) if hasattr(form, "get") else None
    if not isinstance(val, str):
        return None
    stripped = val.strip()
    return stripped or None


def _start_oauth_flow(request: Request, form) -> DeviceFlowStart:
    owner = effective_user(request)
    try:
        label = antigravity_subscription.normalize_account_label(_form_value(form, "label"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    reconnect_auth_id = _form_value(form, "reconnect_auth_id")
    reconnect_endpoint_id = _form_value(form, "reconnect_endpoint_id")

    db = SessionLocal()
    try:
        if reconnect_auth_id:
            auth = antigravity_subscription.find_owned_auth_session(db, reconnect_auth_id, owner)
            if auth is None:
                raise HTTPException(404, "Antigravity account not found for this user.")
            if reconnect_endpoint_id:
                ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == reconnect_endpoint_id).first()
                if ep is None or (ep.owner or None) != (owner or None) or ep.provider_auth_id != auth.id:
                    raise HTTPException(404, "Antigravity endpoint not found for this account.")
            if label:
                try:
                    _assert_label_available(db, owner, label, exclude_auth_id=auth.id)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
        elif label:
            try:
                _assert_label_available(db, owner, label)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
    finally:
        db.close()

    _stop_all_listeners()
    state, verifier, challenge = antigravity_subscription.generate_oauth_pkce()
    try:
        auth_url = antigravity_subscription.build_authorization_url(state, challenge)
    except antigravity_subscription.AntigravitySubscriptionError as exc:
        raise HTTPException(400, str(exc)) from exc

    listener = antigravity_subscription.LocalOAuthCallbackListener(state)
    local_listener_active = listener.start()
    if local_listener_active:
        with _LISTENERS_LOCK:
            _LISTENERS_BY_STATE[state] = listener

    pending = {
        "state": state,
        "verifier": verifier,
        "owner": owner,
        "label": label,
        "reconnect_auth_id": reconnect_auth_id,
        "reconnect_endpoint_id": reconnect_endpoint_id,
        "completed_endpoint": None,
        "completed_error": None,
    }
    response = {
        "verification_uri": auth_url,
        "redirect_uri": antigravity_subscription.ANTIGRAVITY_OAUTH_REDIRECT_URI,
        "local_listener_active": local_listener_active,
        "mode": "reconnect" if reconnect_auth_id else "connect",
    }
    if label:
        response["account_label"] = label
    return DeviceFlowStart(pending=pending, response=response, interval=2, expires_in=900)


def _complete_pending_flow(pending: Dict[str, Any], code: str, state: str) -> Dict[str, Any]:
    expected_state = str(pending.get("state") or "")
    if not code:
        raise ValueError("Missing Google authorization code.")
    if state and not hmac.compare_digest(state, expected_state):
        raise ValueError("Google OAuth state mismatch. Please restart sign-in.")

    tokens = antigravity_subscription.exchange_authorization_code(code, pending["verifier"])
    return _provision_endpoint(
        tokens,
        pending.get("owner"),
        label=pending.get("label") or "",
        reconnect_auth_id=pending.get("reconnect_auth_id"),
        reconnect_endpoint_id=pending.get("reconnect_endpoint_id"),
    )


def _poll_oauth_flow(request: Request, pending: Dict[str, Any]) -> DeviceFlowPoll:
    current_owner = effective_user(request)
    if (pending.get("owner") or None) != (current_owner or None):
        raise HTTPException(403, "This login flow belongs to a different user.")

    state = pending.get("state")
    with _LISTENERS_LOCK:
        completed_endpoint = _COMPLETED_BY_STATE.pop(state, None) if state else None
    if completed_endpoint is not None:
        _stop_listener_for_state(state)
        return DeviceFlowPoll.authorized(completed_endpoint)

    with _LISTENERS_LOCK:
        listener = _LISTENERS_BY_STATE.get(state)
    if listener is not None:
        outcome, err = listener.pop_outcome()
        if err:
            _stop_listener_for_state(state)
            return DeviceFlowPoll.failed(err)
        if outcome:
            code, got_state = outcome
            _stop_listener_for_state(state)
            try:
                endpoint = _complete_pending_flow(pending, code, got_state)
                return DeviceFlowPoll.authorized(endpoint)
            except Exception as exc:
                logger.warning("Antigravity OAuth completion failed: %s", exc)
                return DeviceFlowPoll.failed(str(exc))

    return DeviceFlowPoll.pending("Waiting for Google Antigravity authorization")


def _account_summary(auth, endpoints) -> Dict[str, Any]:
    meta = antigravity_subscription._decode_auth_metadata(getattr(auth, "auth_mode", None))
    return {
        "auth_id": auth.id,
        "label": antigravity_subscription.account_label_from_name(getattr(auth, "label", None)),
        "name": getattr(auth, "label", None) or antigravity_subscription.ANTIGRAVITY_SUBSCRIPTION_LEGACY_NAME,
        "email": str(meta.get("email") or ""),
        "project_id": str(meta.get("project_id") or ""),
        "endpoint_ids": [ep.id for ep in endpoints],
        "connected_at": auth.created_at.isoformat() if getattr(auth, "created_at", None) else None,
        "last_refresh": auth.last_refresh.isoformat() if getattr(auth, "last_refresh", None) else None,
        "connected": bool(getattr(auth, "refresh_token", None)),
    }


def _usage_error_payload(exc: antigravity_subscription.AntigravityUsageUnavailable) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": exc.reason,
        "message": str(exc),
        "status_code": exc.status_code,
        "reconnect_suggested": exc.reason == "reauth",
    }


def setup_antigravity_subscription_routes():
    """Create /api/antigravity-subscription/* routes."""
    router = create_device_flow_router(
        prefix="/api/antigravity-subscription",
        tags=["antigravity-subscription"],
        store=_DEVICE_FLOW_STORE,
        start_flow=_start_oauth_flow,
        poll_flow=_poll_oauth_flow,
    )

    @router.post("/device/complete")
    def device_complete(
        request: Request,
        poll_id: str = Form(...),
        callback_url: str = Form(...),
    ):
        """Complete a remote/headless OAuth flow using the pasted localhost callback URL."""
        require_admin(request)
        pending = _DEVICE_FLOW_STORE.get_payload(poll_id)
        if pending is None:
            raise HTTPException(404, "Unknown or expired Google Antigravity login session.")
        current_owner = effective_user(request)
        if (pending.get("owner") or None) != (current_owner or None):
            raise HTTPException(403, "This login flow belongs to a different user.")

        state = pending.get("state")
        with _LISTENERS_LOCK:
            already = _COMPLETED_BY_STATE.get(state) if state else None
        if already is not None:
            return {"status": "authorized", "endpoint": already}

        code, got_state = antigravity_subscription.parse_authorization_input(callback_url)
        _stop_listener_for_state(state)
        try:
            endpoint = _complete_pending_flow(pending, code, got_state)
        except Exception as exc:
            raise antigravity_subscription.to_http_exception(exc) from exc

        if state:
            with _LISTENERS_LOCK:
                _COMPLETED_BY_STATE[state] = endpoint
        return {"status": "authorized", "endpoint": endpoint}

    @router.get("/accounts")
    def list_accounts(request: Request):
        require_admin(request)
        owner = get_current_user(request)
        db = SessionLocal()
        try:
            rows = _owner_antigravity_auths(db, owner)
            return [_account_summary(auth, _endpoints_for_auth(db, auth.id)) for auth in rows]
        finally:
            db.close()

    @router.get("/accounts/{auth_id}/usage")
    def account_usage(
        request: Request,
        response: Response,
        auth_id: str,
        refresh: bool = False,
    ):
        require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        owner = get_current_user(request)
        db = SessionLocal()
        try:
            auth = antigravity_subscription.find_owned_auth_session(db, auth_id, owner)
            if auth is None:
                raise HTTPException(404, "Antigravity account not found for this user.")
            account = _account_summary(auth, _endpoints_for_auth(db, auth.id))
        finally:
            db.close()

        try:
            usage = antigravity_subscription.get_account_usage(
                auth_id,
                owner=owner,
                force_refresh=bool(refresh),
            )
            return {"available": True, "account": account, "usage": usage}
        except antigravity_subscription.AntigravityUsageUnavailable as exc:
            payload = _usage_error_payload(exc)
            payload["account"] = account
            return payload
        except antigravity_subscription.AntigravitySubscriptionAuthNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    return router
