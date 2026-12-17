"""Tests for src/image_fallback.py — endpoint spec parsing, candidate ordering,
and runtime resolution against a disposable SQLite database."""

import base64
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import src.antigravity_subscription as ag
import src.free_image_providers as free_providers
import src.image_fallback as image_fallback
import src.settings as settings
from core.database import Base, ModelEndpoint
from src import ai_interaction


@pytest.fixture
def session_factory(tmp_path, monkeypatch):
    """Point the module's SessionLocal at a tmp_path-backed SQLite database."""
    engine = create_engine(f"sqlite:///{tmp_path / 'image_fallback.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(image_fallback, "SessionLocal", factory)
    return factory


def _add_endpoint(factory, *, endpoint_id, base_url, api_key=None,
                  is_enabled=True, owner=None):
    db = factory()
    try:
        db.add(ModelEndpoint(
            id=endpoint_id,
            name=f"Image endpoint {endpoint_id}",
            base_url=base_url,
            api_key=api_key,
            is_enabled=is_enabled,
            model_type="image",
            owner=owner,
        ))
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------- parse specs

def test_parse_endpoint_model_spec_splits_endpoint_prefixed_spec():
    assert image_fallback.parse_endpoint_model_spec(
        "endpoint:ep1::gemini-3.1-flash-image"
    ) == ("ep1", "gemini-3.1-flash-image")


def test_parse_endpoint_model_spec_returns_plain_model_id():
    assert image_fallback.parse_endpoint_model_spec(
        "gemini-3.1-flash-image"
    ) == (None, "gemini-3.1-flash-image")
    assert image_fallback.parse_endpoint_model_spec("  gpt-image-1  ") == (
        None, "gpt-image-1"
    )


def test_parse_endpoint_model_spec_handles_empty_and_none():
    assert image_fallback.parse_endpoint_model_spec(None) == (None, "")
    assert image_fallback.parse_endpoint_model_spec("") == (None, "")
    assert image_fallback.parse_endpoint_model_spec("   ") == (None, "")


# ------------------------------------------------------- candidate ordering

def test_build_image_candidate_specs_orders_primary_configured_fallbacks():
    specs = image_fallback.build_image_candidate_specs(
        "endpoint:ep1::model-a",
        "model-b",
        ["model-c", "model-d"],
    )
    assert specs == [
        "endpoint:ep1::model-a",
        "model-b",
        "model-c",
        "model-d",
    ]


def test_build_image_candidate_specs_deduplicates_and_skips_empty():
    specs = image_fallback.build_image_candidate_specs(
        "model-a",
        "model-a",
        [None, "  ", "model-b", "model-a", "model-b", "model-c"],
    )
    assert specs == ["model-a", "model-b", "model-c"]


def test_build_image_candidate_specs_empty_inputs_return_empty_list():
    assert image_fallback.build_image_candidate_specs(None, None, None) == []
    assert image_fallback.build_image_candidate_specs("", "  ", []) == []


# ------------------------------------------------------- runtime resolution

def test_resolve_endpoint_model_runtime_enabled_returns_base_model_headers(
    session_factory, monkeypatch
):
    _add_endpoint(
        session_factory,
        endpoint_id="ep1",
        base_url="https://api.example.com/v1",
        api_key="sk-test-123",
        owner="alice",
    )
    seen = {}

    def fake_resolve(ep, owner=None):
        seen["endpoint_id"] = ep.id
        seen["owner"] = owner
        return "https://api.example.com/v1", "sk-test-123"

    monkeypatch.setattr(image_fallback, "resolve_endpoint_runtime", fake_resolve)

    base, model, headers = image_fallback.resolve_endpoint_model_runtime(
        "ep1", "gemini-3.1-flash-image", owner="alice"
    )

    assert base == "https://api.example.com/v1"
    assert model == "gemini-3.1-flash-image"
    assert headers == {
        "Content-Type": "application/json",
        "Authorization": "Bearer sk-test-123",
    }
    assert seen == {"endpoint_id": "ep1", "owner": "alice"}


def test_resolve_endpoint_model_runtime_omits_authorization_without_api_key(
    session_factory, monkeypatch
):
    _add_endpoint(
        session_factory,
        endpoint_id="ep2",
        base_url="http://localhost:8002/v1",
        api_key=None,
    )
    monkeypatch.setattr(
        image_fallback, "resolve_endpoint_runtime",
        lambda ep, owner=None: ("http://localhost:8002/v1", None),
    )

    base, model, headers = image_fallback.resolve_endpoint_model_runtime(
        "ep2", "flux-dev"
    )

    assert base == "http://localhost:8002/v1"
    assert model == "flux-dev"
    assert headers == {"Content-Type": "application/json"}


def test_resolve_endpoint_model_runtime_raises_when_endpoint_missing(
    session_factory
):
    with pytest.raises(ValueError):
        image_fallback.resolve_endpoint_model_runtime("does-not-exist", "m")


def test_resolve_endpoint_model_runtime_raises_when_endpoint_disabled(
    session_factory
):
    _add_endpoint(
        session_factory,
        endpoint_id="ep-disabled",
        base_url="https://api.example.com/v1",
        is_enabled=False,
    )

    with pytest.raises(ValueError):
        image_fallback.resolve_endpoint_model_runtime("ep-disabled", "m")


def test_resolve_endpoint_model_runtime_raises_when_base_url_empty(
    session_factory, monkeypatch
):
    _add_endpoint(
        session_factory,
        endpoint_id="ep-empty",
        base_url="",
    )
    monkeypatch.setattr(
        image_fallback, "resolve_endpoint_runtime",
        lambda ep, owner=None: ("", None),
    )

    with pytest.raises(ValueError):
        image_fallback.resolve_endpoint_model_runtime("ep-empty", "m")


def test_resolve_endpoint_model_runtime_respects_owner_scope(
    session_factory, monkeypatch
):
    _add_endpoint(
        session_factory,
        endpoint_id="ep-bob",
        base_url="https://api.example.com/v1",
        owner="bob",
    )
    monkeypatch.setattr(
        image_fallback, "resolve_endpoint_runtime",
        lambda ep, owner=None: ("https://api.example.com/v1", None),
    )

    with pytest.raises(ValueError):
        image_fallback.resolve_endpoint_model_runtime(
            "ep-bob", "m", owner="alice"
        )


# --------------------------------------------- do_generate_image fallback

GENERATED_IMAGE_BYTES = b"\x89PNG\r\n\x1a\n" + b"fallback-image-payload"
AG_BASE = "https://daily-cloudcode-pa.googleapis.com"
# The chat URL shape _resolve_model/build_chat_url returns for Antigravity;
# is_antigravity_subscription_base recognises it via the /v1internal: path.
AG_CHAT_URL = f"{AG_BASE}/v1internal:streamGenerateContent"


async def test_do_generate_image_falls_back_to_next_fallback_after_antigravity_503(
        monkeypatch):
    """The primary ``endpoint:<id>::<model>`` spec is tried first and routed
    through ``generate_antigravity_image``. When that call raises a
    ``ValueError`` for a 503 capacity error, ``do_generate_image`` must
    automatically fall back to the next entry in ``image_model_fallbacks``
    (a second Antigravity account) and succeed — without ever reaching the
    later ``pollinations:flux`` entry.
    """
    primary_spec = "endpoint:ep-ag-primary::gemini-3.1-flash-image"
    backup_spec = "endpoint:ep-ag-backup::gemini-3.1-flash-image"

    ag_calls = []

    async def fake_ag_image(url, token, model_id, prompt, **kwargs):
        ag_calls.append((url, token, model_id, prompt))
        if token == "tok-ag-primary":
            raise ValueError(
                "Antigravity image error (503): upstream is at capacity"
            )
        return GENERATED_IMAGE_BYTES

    monkeypatch.setattr(ag, "generate_antigravity_image", fake_ag_image)

    def fake_resolve_endpoint_model(endpoint_id, model_id, owner=None):
        if endpoint_id == "ep-ag-primary":
            return (AG_CHAT_URL, model_id,
                    {"Authorization": "Bearer tok-ag-primary"})
        if endpoint_id == "ep-ag-backup":
            return (AG_CHAT_URL, model_id,
                    {"Authorization": "Bearer tok-ag-backup"})
        raise ValueError(f"Image endpoint '{endpoint_id}' not found or disabled")

    monkeypatch.setattr(
        image_fallback, "resolve_endpoint_model_runtime",
        fake_resolve_endpoint_model,
    )

    free_calls = []

    async def fake_free_image(spec, prompt, size="1024x1024", settings=None):
        free_calls.append(spec)
        raise AssertionError("pollinations fallback must not be reached")

    monkeypatch.setattr(
        free_providers, "generate_free_image_bytes", fake_free_image)

    monkeypatch.setattr(
        settings, "load_settings", lambda: {"image_gen_enabled": True})

    def fake_get_user_setting(key, owner="", default=None):
        if key == "image_model":
            return primary_spec
        if key == "image_model_fallbacks":
            return [backup_spec, "pollinations:flux"]
        return default

    monkeypatch.setattr(settings, "get_user_setting", fake_get_user_setting)

    result = await ai_interaction.do_generate_image(
        json.dumps({"prompt": "a red cube"}), incognito=True)

    assert "error" not in result
    # The primary endpoint:model was tried first and failed with the 503.
    assert ag_calls[0] == (
        AG_CHAT_URL, "tok-ag-primary", "gemini-3.1-flash-image", "a red cube")
    # The next image_model_fallbacks entry (second Antigravity account) was
    # tried automatically and its image was returned.
    assert ag_calls[1] == (
        AG_CHAT_URL, "tok-ag-backup", "gemini-3.1-flash-image", "a red cube")
    assert result["image_model"] == "gemini-3.1-flash-image"
    assert result["image_prompt"] == "a red cube"
    assert result["image_url"].startswith("data:image/png;base64,")
    assert base64.b64decode(
        result["image_url"].split(",", 1)[1]) == GENERATED_IMAGE_BYTES
    # Incognito: no gallery record, no disk artifact.
    assert result["image_id"] is None
    # The later pollinations:flux fallback was never needed.
    assert free_calls == []
