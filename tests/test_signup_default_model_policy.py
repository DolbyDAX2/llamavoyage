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
- ``POST /api/auth/signup`` is gated on the owner referral answer
  (case/accent-insensitive): missing or wrong answers get 403 and create no
  account, while ``"fatih"`` / ``"FATİH"`` succeed.
- ``GET /api/models`` (ordinary picker feed, without ``foreground_fallback``)
  filters items/models down to the signed-in non-admin user's
  ``allowed_models``; ``block_all_models=True`` yields an empty feed.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.auth
import core.database
import core.notes_sharing
from core.auth import AuthManager
from core.database import ModelEndpoint
from routes import model_routes
from routes.auth_routes import SESSION_COOKIE, setup_auth_routes
from src.model_policy import allowed_models_for_owner, is_model_allowed
from tests.helpers.database import disposable_database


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
        json={
            "username": "newbie",
            "password": "NewbiePass12345!",
            "referral_answer": "Fatih",
        },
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
        json={
            "username": "restricted-user",
            "password": "RestrictedPass12345!",
            "referral_answer": "Fatih",
        },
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
        json={
            "username": "open-user",
            "password": "OpenPass12345!",
            "referral_answer": "Fatih",
        },
    )
    assert response.status_code == 200

    privs = mgr.get_privileges("open-user")
    assert privs["block_all_models"] is False
    assert privs["allowed_models_restricted"] is False
    allowed = allowed_models_for_owner("open-user", auth_manager=mgr)
    assert allowed is None
    assert is_model_allowed("literally-any-model", allowed) is True


# ── Signup referral answer ──────────────────────────────────────────────


def test_signup_requires_correct_referral_answer(
    tmp_path, isolated_account_cleanup, monkeypatch
):
    """Signup is gated on the owner referral answer: a missing or wrong
    answer gets 403 and creates no account, while case/accent-insensitive
    matches (``"fatih"``, ``"FATİH"``) succeed."""
    monkeypatch.setenv("LLAMAVOYAGE_SIGNUP_REFERRAL_ANSWER", "Fatih")
    mgr = _configured_manager(tmp_path)

    # The signup rate limiter is per-router (3 requests / 300s), so the
    # rejected and accepted scenarios get separate apps to stay in budget.
    reject_client = TestClient(_app_for(mgr))

    empty_resp = reject_client.post(
        "/api/auth/signup",
        json={"username": "empty-ref", "password": "EmptyPass12345!"},
    )
    assert empty_resp.status_code == 403

    wrong_resp = reject_client.post(
        "/api/auth/signup",
        json={
            "username": "wrong-ref",
            "password": "WrongPass12345!",
            "referral_answer": "definitely-not-it",
        },
    )
    assert wrong_resp.status_code == 403

    assert "empty-ref" not in mgr.users
    assert "wrong-ref" not in mgr.users

    accept_client = TestClient(_app_for(mgr))
    for index, answer in enumerate(("fatih", "FATİH")):
        resp = accept_client.post(
            "/api/auth/signup",
            json={
                "username": f"ref-user-{index}",
                "password": "ReferralPass12345!",
                "referral_answer": answer,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"ok": True, "message": "Account created"}

    assert mgr.is_admin("ref-user-0") is False
    assert mgr.is_admin("ref-user-1") is False


# ── GET /api/models picker feed honours the per-user allowlist ─────────


@pytest.fixture
def picker_api(monkeypatch, tmp_path):
    """Real ``GET /api/models`` stack on a disposable DB, signed in as the
    non-admin user ``picker``."""
    mgr = _configured_manager(tmp_path)
    mgr.create_user("picker", "PickerPass12345!", is_admin=False)

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(model_routes, "SessionLocal", factory)
        monkeypatch.setattr(model_routes, "_load_settings", lambda: {})

        app = FastAPI()
        app.state.auth_manager = mgr

        @app.middleware("http")
        async def _signed_in(request, call_next):
            request.state.current_user = "picker"
            return await call_next(request)

        app.include_router(model_routes.setup_model_routes(model_discovery=None))
        with TestClient(app) as client:
            yield client, mgr, factory


def _seed_endpoint(factory, endpoint_id, owner, models):
    with factory() as db:
        db.add(ModelEndpoint(
            id=endpoint_id,
            name=f"Fixture {endpoint_id}",
            base_url="http://model.invalid/v1",
            owner=owner,
            is_enabled=True,
            cached_models=json.dumps(models),
        ))
        db.commit()


def test_models_picker_feed_filters_by_user_allowed_models(picker_api):
    """Ordinary picker feed (no ``foreground_fallback``): a restricted
    non-admin only sees their allowed models; disallowed models, the shared
    endpoint's models and another user's endpoint are all excluded."""
    client, mgr, factory = picker_api
    mgr.set_privileges("picker", {
        "allowed_models": ["qwen4-35b-a3b-gsq-vl"],
        "allowed_models_restricted": True,
        "block_all_models": False,
    })
    _seed_endpoint(factory, "ep-pick", "picker", ["qwen4-35b-a3b-gsq-vl", "gpt-4o-mini"])
    _seed_endpoint(factory, "ep-shared", None, ["shared-secret-model"])
    _seed_endpoint(factory, "ep-other", "someone-else", ["other-users-model"])

    response = client.get("/api/models")

    assert response.status_code == 200
    data = response.json()
    assert data["hosts"] == []
    assert len(data["items"]) == 1
    assert data["items"][0]["endpoint_id"] == "ep-pick"
    visible = {
        model
        for item in data["items"]
        for model in list(item.get("models") or []) + list(item.get("models_extra") or [])
    }
    assert visible == {"qwen4-35b-a3b-gsq-vl"}


def test_models_picker_block_all_returns_empty_items(picker_api):
    """``block_all_models=True`` makes the ordinary picker feed empty."""
    client, mgr, factory = picker_api
    mgr.set_privileges("picker", {
        "allowed_models": [],
        "allowed_models_restricted": True,
        "block_all_models": True,
    })
    _seed_endpoint(factory, "ep-pick", "picker", ["qwen4-35b-a3b-gsq-vl"])

    response = client.get("/api/models")

    assert response.status_code == 200
    assert response.json() == {"hosts": [], "items": []}