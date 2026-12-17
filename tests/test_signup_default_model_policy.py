"""Tests for the default signup model policy.

Covers:
- Fresh ``AuthManager.default_signup_model_policy`` defaults (block all).
- ``POST /api/auth/signup`` applies the default policy: the new non-admin
  account may use no models (``allowed_models_for_owner`` -> ``frozenset()``).
- Admin ``PUT /api/auth/signup-model-policy`` with a specific allowlist is
  applied to newly signed-up users (normalized model IDs only), while
  non-admin callers get 403 on ``GET``/``PUT /api/auth/signup-model-policy``.
- Admin ``PUT /api/auth/signup-model-policy`` with an unrestricted policy
  (``allowed_models_restricted=False``, ``block_all_models=False``) grants
  full model access to newly signed-up users.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.auth
import core.database
import core.notes_sharing
from core.auth import AuthManager
from routes.auth_routes import SESSION_COOKIE, setup_auth_routes
from src.model_policy import allowed_models_for_owner, is_model_allowed


@pytest.fixture(autouse=True)
def _auth_enabled_env(monkeypatch):
    """``allowed_models_for_owner`` short-circuits to ``None`` when auth is
    disabled; pin the env so policy resolution is deterministic."""
    monkeypatch.delenv("AUTH_ENABLED", raising=False)


@pytest.fixture
def isolated_account_cleanup(monkeypatch, tmp_path):
    """Keep ``create_user(clean_orphaned=True)`` off shared/persistent state."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'signup_policy.db'}",
        connect_args={"check_same_thread": False},
    )
    core.database.Base.metadata.create_all(engine)
    monkeypatch.setattr(core.database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(core.auth, "delete_api_tokens_for_user", lambda db, username: 0)
    monkeypatch.setattr(
        core.notes_sharing, "purge_notes_owned_by", lambda username, db=None: {}
    )


def _configured_manager(tmp_path) -> AuthManager:
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.signup_enabled = True
    return mgr


def _app_for(mgr: AuthManager) -> FastAPI:
    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    return app


# ── Fresh defaults ──────────────────────────────────────────────────────


def test_fresh_manager_default_signup_model_policy_blocks_all(tmp_path):
    """A never-configured manager defaults to the safe block-all policy."""
    mgr = AuthManager(str(tmp_path / "auth.json"))

    policy = mgr.default_signup_model_policy

    assert policy["block_all_models"] is True
    assert policy["allowed_models_restricted"] is True
    assert policy["allowed_models"] == []


# ── Signup applies the default policy ───────────────────────────────────


def test_signup_with_default_policy_creates_non_admin_with_all_models_blocked(
    tmp_path, isolated_account_cleanup
):
    """Default policy: signup yields a non-admin allowed no models at all."""
    mgr = _configured_manager(tmp_path)
    client = TestClient(_app_for(mgr))

    response = client.post(
        "/api/auth/signup",
        json={"username": "newbie", "password": "NewbiePass12345!"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "message": "Account created"}
    assert mgr.is_admin("newbie") is False
    privs = mgr.get_privileges("newbie")
    assert privs["block_all_models"] is True
    assert privs["allowed_models"] == []
    assert allowed_models_for_owner("newbie", auth_manager=mgr) == frozenset()
    assert (
        is_model_allowed("any-model", allowed_models_for_owner("newbie", auth_manager=mgr))
        is False
    )


# ── Admin allowlist applies to new signups; non-admins get 403 ─────────


def test_admin_put_allowlist_applies_to_new_signups(tmp_path, isolated_account_cleanup):
    """Admin-configured allowlist restricts newly signed-up users to exactly
    those (normalized) model IDs."""
    mgr = _configured_manager(tmp_path)
    admin_token = mgr.create_session_trusted("admin")
    client = TestClient(_app_for(mgr))
    client.cookies.set(SESSION_COOKIE, admin_token)

    put = client.put(
        "/api/auth/signup-model-policy",
        json={
            "allowed_models": ["Model-Alpha", " model-beta "],
            "allowed_models_restricted": True,
            "block_all_models": False,
        },
    )
    assert put.status_code == 200
    assert put.json() == {
        "ok": True,
        "allowed_models": ["Model-Alpha", "model-beta"],
        "allowed_models_restricted": True,
        "block_all_models": False,
    }

    got = client.get("/api/auth/signup-model-policy")
    assert got.status_code == 200
    assert got.json() == mgr.default_signup_model_policy

    response = client.post(
        "/api/auth/signup",
        json={"username": "restricted-user", "password": "RestrictedPass12345!"},
    )
    assert response.status_code == 200

    allowed = allowed_models_for_owner("restricted-user", auth_manager=mgr)
    assert allowed == frozenset({"model-alpha", "model-beta"})
    assert is_model_allowed("MODEL-ALPHA", allowed) is True
    assert is_model_allowed("model-beta", allowed) is True
    assert is_model_allowed("some-other-model", allowed) is False


def test_signup_model_policy_endpoints_forbid_non_admin(tmp_path, isolated_account_cleanup):
    """GET/PUT /api/auth/signup-model-policy are admin-only: anonymous and
    non-admin callers both receive 403 and the stored policy stays intact."""
    mgr = _configured_manager(tmp_path)
    mgr.create_user("member", "MemberPass12345!", is_admin=False)
    member_token = mgr.create_session_trusted("member")
    app = _app_for(mgr)

    member_client = TestClient(app)
    member_client.cookies.set(SESSION_COOKIE, member_token)
    anonymous_client = TestClient(app)

    allowlist_body = {
        "allowed_models": ["sneaky-model"],
        "allowed_models_restricted": True,
        "block_all_models": False,
    }

    assert member_client.get("/api/auth/signup-model-policy").status_code == 403
    assert member_client.put("/api/auth/signup-model-policy", json=allowlist_body).status_code == 403
    assert anonymous_client.get("/api/auth/signup-model-policy").status_code == 403
    assert anonymous_client.put("/api/auth/signup-model-policy", json=allowlist_body).status_code == 403

    # The failed attempts must not have mutated the admin-configured default.
    policy = mgr.default_signup_model_policy
    assert policy["block_all_models"] is True
    assert policy["allowed_models_restricted"] is True
    assert policy["allowed_models"] == []


# ── Unrestricted policy grants full access ──────────────────────────────


def test_admin_unrestricted_policy_grants_full_model_access_to_new_signups(
    tmp_path, isolated_account_cleanup
):
    """Unrestricted default (no restriction, no block) leaves new accounts
    with full model access (``allowed_models_for_owner`` -> ``None``)."""
    mgr = _configured_manager(tmp_path)
    admin_token = mgr.create_session_trusted("admin")
    client = TestClient(_app_for(mgr))
    client.cookies.set(SESSION_COOKIE, admin_token)

    put = client.put(
        "/api/auth/signup-model-policy",
        json={
            "allowed_models": [],
            "allowed_models_restricted": False,
            "block_all_models": False,
        },
    )
    assert put.status_code == 200
    assert put.json() == {
        "ok": True,
        "allowed_models": [],
        "allowed_models_restricted": False,
        "block_all_models": False,
    }

    response = client.post(
        "/api/auth/signup",
        json={"username": "open-user", "password": "OpenPass12345!"},
    )
    assert response.status_code == 200

    privs = mgr.get_privileges("open-user")
    assert privs["block_all_models"] is False
    assert privs["allowed_models_restricted"] is False
    allowed = allowed_models_for_owner("open-user", auth_manager=mgr)
    assert allowed is None
    assert is_model_allowed("literally-any-model", allowed) is True