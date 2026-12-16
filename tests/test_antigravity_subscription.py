"""Built-in Google Antigravity subscription: OAuth, payload translation, SSE,
endpoint resolution, device-flow routes, and the shared frontend modules.

Covers:
1. ``is_antigravity_subscription_base`` host/path detection.
2. PKCE generation + ``parse_authorization_input`` callback forms.
3. ``convert_schema_to_gemini`` / ``build_antigravity_payload`` translation.
4. ``parse_antigravity_sse_event`` Cloud Code SSE unwrapping.
5. ``resolve_endpoint_runtime`` / ``build_chat_url`` / ``build_headers`` /
   ``_detect_provider`` routing for ``antigravity-subscription`` without
   regressing ``chatgpt-subscription``.
6. Device-flow HTTP routes over an isolated temp SQLite DB (start/complete/
   poll) with mocked token exchange, project discovery and model fetch.
7. Node-driven checks of ``PROVIDER_DEVICE_FLOWS`` and the usage-card
   endpoint helpers.
"""

import asyncio
import base64
import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.antigravity_subscription_routes as ars
import src.antigravity_subscription as ag
import src.chatgpt_subscription as chatgpt_subscription
import src.endpoint_resolver as endpoint_resolver
from core.database import ModelEndpoint, ProviderAuthSession
from routes.device_flow import PendingDeviceFlowStore
from tests.helpers.database import disposable_database

_REPO = Path(__file__).resolve().parent.parent
_PROVIDER = ag.ANTIGRAVITY_SUBSCRIPTION_PROVIDER
_AG_BASE = ag.DEFAULT_ANTIGRAVITY_SUBSCRIPTION_BASE_URL
_CLOUDCODE_BASE = ag.ANTIGRAVITY_CLOUDCODE_BASE
_CHATGPT_BASE = "https://chatgpt.com/backend-api/codex"
_MODELS = ["claude-opus-5-5", "gemini-3.1-pro-high"]


# ── 1. Antigravity base URL detection ─────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "https://daily-cloudcode-pa.googleapis.com/antigravity",
    "https://daily-cloudcode-pa.googleapis.com/antigravity/",
    "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
    "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
    "https://cloudcode-pa.googleapis.com/antigravity",
    "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
    "daily-cloudcode-pa.googleapis.com/antigravity",  # scheme-less form
])
def test_antigravity_base_detection_positive(url):
    assert ag.is_antigravity_subscription_base(url) is True


@pytest.mark.parametrize("url", [
    "https://generativelanguage.googleapis.com/v1beta/models",
    "https://generativelanguage.googleapis.com/antigravity",
    "https://api.openai.com/v1",
    "https://daily-cloudcode-pa.googleapis.com/v1/models",
    "https://daily-cloudcode-pa.googleapis.com/",
    "https://cloudcode-pa.googleapis.com/v1/models",
    "",
    None,
])
def test_antigravity_base_detection_negative(url):
    assert ag.is_antigravity_subscription_base(url) is False


# ── 2. PKCE + authorization input parsing ─────────────────────────────────────

def test_generate_oauth_pkce_challenge_is_s256_of_verifier():
    state, verifier, challenge = ag.generate_oauth_pkce()
    assert state and verifier and challenge
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    assert challenge == expected
    # urlsafe, unpadded, and fresh on every call
    for value in (state, verifier, challenge):
        assert "=" not in value and "+" not in value and "/" not in value
    state2, verifier2, _ = ag.generate_oauth_pkce()
    assert (state2, verifier2) != (state, verifier)


def test_build_authorization_url_contains_pkce_and_oauth_params(monkeypatch):
    monkeypatch.setattr(ag, "ANTIGRAVITY_OAUTH_CLIENT_ID", "test-oauth-client-id")
    monkeypatch.setattr(ag, "ANTIGRAVITY_OAUTH_CLIENT_SECRET", "test-oauth-client-secret")
    state, _, challenge = ag.generate_oauth_pkce()
    url = ag.build_authorization_url(state, challenge)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    qs = parse_qs(urlparse(url).query)
    assert qs["response_type"] == ["code"]
    assert qs["code_challenge"] == [challenge]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [state]
    assert qs["client_id"] == ["test-oauth-client-id"]
    assert qs["redirect_uri"] == [ag.ANTIGRAVITY_OAUTH_REDIRECT_URI]
    assert qs["access_type"] == ["offline"]
    scope = qs["scope"][0]
    for required_scope in ag.ANTIGRAVITY_OAUTH_SCOPES:
        assert required_scope in scope


@pytest.mark.parametrize("raw,expected", [
    # Full localhost callback URL.
    ("http://localhost:51121/oauth-callback?code=abc&state=xyz", ("abc", "xyz")),
    ("http://localhost:51121/oauth-callback?code=abc%20x&state=xyz", ("abc x", "xyz")),
    # code#state fragment form.
    ("abc123#mystate", ("abc123", "mystate")),
    # Bare query-string forms.
    ("code=abc&state=xyz", ("abc", "xyz")),
    ("?code=abc&state=xyz", ("abc", "xyz")),
    # Bare code, empty input, and error redirects.
    ("plain-code", ("plain-code", "")),
    ("", ("", "")),
    ("http://localhost:51121/oauth-callback?error=access_denied", ("", "")),
])
def test_parse_authorization_input_forms(raw, expected):
    assert ag.parse_authorization_input(raw) == expected


# ── 3. Schema conversion + Cloud Code payload building ────────────────────────

def test_convert_schema_to_gemini_uppercases_types_and_maps_containers():
    schema = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name"},
            "count": {"type": ["integer", "null"]},
            "mode": {"type": "string", "enum": ["fast", "slow"]},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["city"],
    }
    assert ag.convert_schema_to_gemini(schema) == {
        "type": "OBJECT",
        "required": ["city"],
        "properties": {
            "city": {"type": "STRING", "description": "City name"},
            "count": {"type": "INTEGER"},
            "mode": {"type": "STRING", "enum": ["fast", "slow"]},
            "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
    }
    assert ag.convert_schema_to_gemini("not-a-dict") is None
    assert ag.convert_schema_to_gemini(None) is None


def _assistant_tool_call_message():
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_123|sig_abc",
            "type": "function",
            "function": {"name": "get_weather", "arguments": json.dumps({"city": "Paris"})},
        }],
    }


def test_payload_preserves_system_tools_temperature_and_thinking():
    messages = [
        {"role": "system", "content": "You are a terse bot."},
        {"role": "user", "content": "Hi"},
    ]
    tools = [{"type": "function", "function": {
        "name": "get_weather",
        "description": "Fetch the weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    }}]
    payload = ag.build_antigravity_payload(
        "gemini-3-flash", messages, project_id="proj-42",
        temperature=0.7, max_tokens=2048, tools=tools,
        reasoning_effort="high",
    )
    assert payload["model"] == "gemini-3-flash"
    assert payload["project"] == "proj-42"
    assert payload["userAgent"] == "antigravity"
    assert payload["requestType"] == "agent"
    assert payload["requestId"].startswith("agent/")

    req = payload["request"]
    assert req["systemInstruction"] == {
        "role": "user",
        "parts": [
            {"text": "You are Antigravity, an AI assistant designed by Google DeepMind."},
            {"text": "You are a terse bot."},
        ],
    }
    decls = req["tools"][0]["functionDeclarations"]
    assert decls == [{
        "name": "get_weather",
        "description": "Fetch the weather",
        "parameters": {
            "type": "OBJECT",
            "required": ["city"],
            "properties": {"city": {"type": "STRING", "description": "City name"}},
        },
    }]
    gen = req["generationConfig"]
    assert gen["temperature"] == 0.7
    assert gen["maxOutputTokens"] == 2048
    assert gen["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    # sessionId is derived from the first user text.
    assert req["sessionId"] == hashlib.sha256("Hi".encode("utf-8")).hexdigest()[:32]


def test_payload_disables_thinking_for_off_and_none():
    msgs = [{"role": "user", "content": "Hi"}]
    p_mode = ag.build_antigravity_payload("gemini-3-flash", msgs, thinking_mode="off")
    p_effort = ag.build_antigravity_payload("gemini-3-flash", msgs, reasoning_effort="none")
    for payload in (p_mode, p_effort):
        assert payload["request"]["generationConfig"]["thinkingConfig"] == {
            "thinkingBudget": 0, "includeThoughts": False,
        }
    # flash-lite uses the UNSPECIFIED level instead of a zero budget.
    p_lite = ag.build_antigravity_payload("gemini-2.5-flash-lite", msgs, thinking_mode="off")
    assert p_lite["request"]["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "THINKING_LEVEL_UNSPECIFIED", "includeThoughts": False,
    }


def test_payload_thinking_variants_per_model_family():
    msgs = [{"role": "user", "content": "Hi"}]
    # gpt-oss never gets a thinking config.
    p_oss = ag.build_antigravity_payload(
        "gpt-oss-20b", msgs, thinking_mode="high", temperature=0.5)
    gen = p_oss["request"]["generationConfig"]
    assert gen["temperature"] == 0.5
    assert "thinkingConfig" not in gen
    # Gemini 3 models honor an explicit effort as a thinkingLevel tier
    # instead of clamping to the legacy 10001 budget.
    p_encoded = ag.build_antigravity_payload(
        "gemini-3.1-pro-high", msgs, reasoning_effort="low")
    assert p_encoded["request"]["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True, "thinkingLevel": "LOW",
    }
    # Claude maps effort to a budget and lifts maxOutputTokens around it.
    p_claude = ag.build_antigravity_payload("claude-opus-5-5", msgs, reasoning_effort="high")
    gen = p_claude["request"]["generationConfig"]
    assert gen["thinkingConfig"] == {"includeThoughts": True, "thinkingBudget": 24576}
    assert gen["maxOutputTokens"] == 49152  # min(24576 * 2, 65536)


def test_payload_hydrogen_defaults_send_include_thoughts_only():
    # Hydrogen models carry their own upstream thinkingLevel tier: with no
    # explicit mode/effort the payload must enable thoughts without clamping
    # to a hardcoded budget (legacy 10001 / zero-budget behavior is gone).
    msgs = [{"role": "user", "content": "Hi"}]
    for model in ("gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"):
        payload = ag.build_antigravity_payload(model, msgs)
        assert payload["request"]["generationConfig"]["thinkingConfig"] == {
            "includeThoughts": True,
        }


def test_payload_hydrogen_explicit_effort_budgets():
    msgs = [{"role": "user", "content": "Hi"}]
    expected = {
        "low": {"includeThoughts": True, "thinkingBudget": 4096},
        "medium": {"includeThoughts": True, "thinkingBudget": 10001},
        "high": {"includeThoughts": True, "thinkingBudget": 24576},
        "xhigh": {"includeThoughts": True, "thinkingBudget": 32768},
        "none": {"thinkingBudget": 0, "includeThoughts": False},
    }
    for effort, cfg in expected.items():
        payload = ag.build_antigravity_payload(
            "gemini-4-hydrogen-medium", msgs, reasoning_effort=effort)
        assert payload["request"]["generationConfig"]["thinkingConfig"] == cfg, effort


def test_antigravity_metadata_restart_fallback_for_hydrogen():
    # Even with a cold catalog cache (restart before any model fetch), the
    # slug-inferred metadata still resolves hydrogen defaults and levels.
    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    try:
        meta = ag.get_antigravity_model_metadata("gemini-4-hydrogen-medium")
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    assert meta is not None
    assert meta["default_reasoning_level"] == "medium"
    assert "xhigh" in meta["supported_reasoning_levels"]


def test_validate_reasoning_effort_accepts_antigravity_efforts():
    from src import model_profiles

    for effort in ("low", "medium", "high", "xhigh"):
        assert model_profiles.validate_reasoning_effort_for_model(
            "gemini-4-hydrogen-medium", effort) == effort
    # Unsupported levels are rejected (None), including xhigh on a
    # low/medium/high-only Claude slug and the "default" sentinel.
    assert model_profiles.validate_reasoning_effort_for_model(
        "claude-opus-5-5-high", "xhigh") is None
    assert model_profiles.validate_reasoning_effort_for_model(
        "gemini-4-hydrogen-medium", "default") is None


def test_resolve_session_thinking_mode_for_antigravity_sessions():
    from src.model_profiles import resolve_session_thinking_mode

    ag_url = ag.ANTIGRAVITY_CLOUDCODE_BASE + "/v1internal:streamGenerateContent"

    # Antigravity session with the UI Default state (thinking_mode="off")
    # means "unset" upstream, not disabled thinking.
    sess = SimpleNamespace(
        model="gemini-4-hydrogen-medium", endpoint_url=ag_url, thinking_mode="off")
    assert resolve_session_thinking_mode(sess) == (None, None)

    # An effort-mode session default maps to (None, effort).
    sess_effort = SimpleNamespace(
        model="gemini-4-hydrogen-medium", endpoint_url=ag_url,
        thinking_mode="effort:high")
    assert resolve_session_thinking_mode(sess_effort) == (None, "high")

    # An explicit thinking mode always wins over the session default.
    assert resolve_session_thinking_mode(
        sess, explicit_thinking_mode="off") == ("off", None)

    # Generic non-toggle models keep the legacy off behavior.
    gpt_sess = SimpleNamespace(
        model="gpt-4o", endpoint_url="https://api.openai.com/v1",
        thinking_mode="off")
    assert resolve_session_thinking_mode(gpt_sess) == ("off", None)


def test_effort_mode_maps_antigravity_efforts():
    from routes.history.history_routes import _effort_mode

    assert _effort_mode("gemini-4-hydrogen-medium", "high") == "effort:high"
    assert _effort_mode("gemini-4-hydrogen-high", "medium") == "effort:medium"


def test_payload_caps_max_output_tokens_per_model():
    msgs = [{"role": "user", "content": "Hi"}]
    p = ag.build_antigravity_payload("gemini-2.5-flash", msgs, max_tokens=100_000)
    # "2.5-" ceiling is 32768.
    assert p["request"]["generationConfig"]["maxOutputTokens"] == 32768


def test_payload_splits_signed_tool_call_and_aggregates_tool_responses():
    messages = [
        {"role": "user", "content": "Weather in Paris?"},
        _assistant_tool_call_message(),
        # No explicit name: resolved from the preceding assistant tool_calls map.
        {"role": "tool", "tool_call_id": "call_123|sig_zzz", "content": "Sunny"},
        # List content is joined; a second response aggregates into the same turn.
        {"role": "tool", "tool_call_id": "call_456", "name": "lookup",
         "content": [{"text": "4"}, {"text": "2"}]},
    ]
    payload = ag.build_antigravity_payload("gemini-3-flash", messages)
    contents = payload["request"]["contents"]
    assert len(contents) == 3
    assert contents[0] == {"role": "user", "parts": [{"text": "Weather in Paris?"}]}

    model_turn = contents[1]
    assert model_turn["role"] == "model"
    fc_part = model_turn["parts"][0]
    assert fc_part["functionCall"] == {
        "id": "call_123", "name": "get_weather", "args": {"city": "Paris"},
    }
    assert fc_part["thoughtSignature"] == "sig_abc"

    resp_turn = contents[2]
    assert resp_turn["role"] == "user"
    assert resp_turn["parts"] == [
        {"functionResponse": {"name": "get_weather", "id": "call_123",
                              "response": {"output": "Sunny"}}},
        {"functionResponse": {"name": "lookup", "id": "call_456",
                              "response": {"output": "4\n2"}}},
    ]


def test_payload_empty_messages_fall_back_to_hello_turn():
    payload = ag.build_antigravity_payload("gemini-3-flash", [])
    req = payload["request"]
    assert req["contents"] == [{"role": "user", "parts": [{"text": "Hello"}]}]
    assert req["sessionId"] == hashlib.sha256("Hello".encode("utf-8")).hexdigest()[:32]
    assert "project" not in payload
    assert "tools" not in req
    # No temperature/max tokens requested, but the default thinking config applies.
    assert req["generationConfig"] == {
        "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 10001}}


# ── 4. Cloud Code SSE event parsing ───────────────────────────────────────────

def test_parse_sse_unwraps_cloudcode_response_envelope():
    raw = json.dumps({"response": {
        "candidates": [{"content": {"parts": [
            {"text": "pondering", "thought": True},
            {"text": "Hello!"},
            {"functionCall": {"id": "call_9", "name": "get_weather",
                              "args": {"city": "Paris"}},
             "thoughtSignature": "sig9"},
        ]}}],
        "modelVersion": "gemini-3.1-pro-high",
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 34},
    }})
    assert ag.parse_antigravity_sse_event(raw) == {
        "texts": ["Hello!"],
        "thoughts": ["pondering"],
        "tool_calls": [{"id": "call_9|sig9", "name": "get_weather",
                        "arguments": '{"city": "Paris"}'}],
        "model": "gemini-3.1-pro-high",
        "input_tokens": 12,
        "output_tokens": 34,
    }


def test_parse_sse_unwrapped_event_generates_ids_and_reads_usage():
    raw = json.dumps({
        "candidates": [{"parts": [
            {"functionCall": {"name": "lookup", "args": "{\"q\": 1}"}},
            {"text": "done"},
            {"functionCall": {"id": "call_x", "name": "f2"},
             "thought_signature": "s1"},
        ]}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 7},
    })
    ev = ag.parse_antigravity_sse_event(raw)
    assert ev["texts"] == ["done"]
    assert ev["thoughts"] == []
    assert ev["model"] == ""
    assert (ev["input_tokens"], ev["output_tokens"]) == (5, 7)
    generated, signed = ev["tool_calls"]
    assert generated == {"id": generated["id"], "name": "lookup", "arguments": '{"q": 1}'}
    assert generated["id"].startswith("call_") and "|" not in generated["id"]
    assert len(generated["id"]) == len("call_") + 16
    assert signed["id"] == "call_x|s1"
    assert signed["arguments"] == "{}"


def test_parse_sse_skips_empty_and_malformed_parts():
    raw = json.dumps({"candidates": [{"content": {"parts": [
        {"text": "", "thought": True},
        {"text": "real"},
        "junk",
        42,
    ]}}]})
    ev = ag.parse_antigravity_sse_event(raw)
    assert ev["texts"] == ["real"]
    assert ev["thoughts"] == []
    assert ev["tool_calls"] == []
    assert (ev["input_tokens"], ev["output_tokens"]) == (0, 0)


def test_parse_sse_inner_response_overrides_top_level_keys():
    raw = json.dumps({
        "response": {"modelVersion": "inner", "candidates": []},
        "modelVersion": "outer",
    })
    assert ag.parse_antigravity_sse_event(raw)["model"] == "inner"


# ── 5. Endpoint resolution + provider detection ───────────────────────────────

@pytest.fixture
def no_dns(monkeypatch):
    """Keep endpoint URL preparation off the network."""
    monkeypatch.setattr(endpoint_resolver, "_resolve_tailscale_host", lambda hostname: None)


def test_detect_provider_routes_antigravity_and_keeps_chatgpt_intact():
    from src.llm_core import _detect_provider

    assert _detect_provider("https://daily-cloudcode-pa.googleapis.com/antigravity") == "antigravity-subscription"
    assert _detect_provider(
        "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse"
    ) == "antigravity-subscription"
    assert _detect_provider(
        "https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent"
    ) == "antigravity-subscription"
    assert _detect_provider(_CHATGPT_BASE) == "chatgpt-subscription"
    # Generative Language API and generic hosts stay on the OpenAI path.
    assert _detect_provider("https://generativelanguage.googleapis.com/v1beta/models") == "openai"
    assert _detect_provider("https://api.openai.com/v1") == "openai"


def test_build_chat_url_antigravity_uses_v1internal_stream(no_dns):
    url = endpoint_resolver.build_chat_url("https://daily-cloudcode-pa.googleapis.com/antigravity")
    # The stored chat URL stays query-free; llm_core appends ``?alt=sse``
    # when it builds the actual streaming request target.
    assert url == f"{_CLOUDCODE_BASE}/v1internal:streamGenerateContent"
    assert "?" not in url


def test_build_chat_url_chatgpt_subscription_still_appends_responses(no_dns):
    url = endpoint_resolver.build_chat_url(_CHATGPT_BASE)
    assert url == f"{_CHATGPT_BASE}/responses"


def test_build_chat_url_generic_openai_compatible(no_dns):
    url = endpoint_resolver.build_chat_url("https://api.example.com/v1")
    assert url == "https://api.example.com/v1/chat/completions"


def test_build_models_url_subscription_providers_have_no_model_list(no_dns):
    assert endpoint_resolver.build_models_url(
        "https://daily-cloudcode-pa.googleapis.com/antigravity") is None
    assert endpoint_resolver.build_models_url(_CHATGPT_BASE) is None
    assert endpoint_resolver.build_models_url(
        "https://api.example.com/v1") == "https://api.example.com/v1/models"


def test_build_headers_per_subscription_provider():
    h = endpoint_resolver.build_headers("tok-ag", "https://daily-cloudcode-pa.googleapis.com/antigravity")
    assert h["Content-Type"] == "application/json"
    assert h["Authorization"] == "Bearer tok-ag"
    assert h["User-Agent"].startswith("antigravity/cli/")

    h2 = endpoint_resolver.build_headers("tok-cg", _CHATGPT_BASE)
    assert h2["Authorization"] == "Bearer tok-cg"
    assert h2["User-Agent"] == "Odysseus ChatGPT Subscription"
    assert "text/event-stream" in h2["Accept"]


def test_resolve_endpoint_runtime_routes_antigravity_auth(monkeypatch):
    calls = []

    def fake_ag(auth_id, owner=None, **kwargs):
        calls.append(("antigravity", auth_id, owner))
        return {"base_url": _CLOUDCODE_BASE, "api_key": "tok-ag"}

    def unused_chatgpt(*args, **kwargs):
        raise AssertionError("ChatGPT resolver must not run for an antigravity base")

    monkeypatch.setattr(ag, "resolve_runtime_credentials", fake_ag)
    monkeypatch.setattr(chatgpt_subscription, "resolve_runtime_credentials", unused_chatgpt)

    ep = SimpleNamespace(base_url=_AG_BASE, api_key=None, provider_auth_id="auth-ag")
    base, key = endpoint_resolver.resolve_endpoint_runtime(ep, owner="alice")
    assert (base, key) == (_CLOUDCODE_BASE, "tok-ag")
    assert calls == [("antigravity", "auth-ag", "alice")]


def test_resolve_endpoint_runtime_routes_chatgpt_auth(monkeypatch):
    calls = []

    def fake_cg(auth_id, owner=None, **kwargs):
        calls.append(("chatgpt", auth_id, owner))
        return {"base_url": _CHATGPT_BASE, "api_key": "tok-cg"}

    def unused_ag(*args, **kwargs):
        raise AssertionError("Antigravity resolver must not run for a chatgpt base")

    monkeypatch.setattr(chatgpt_subscription, "resolve_runtime_credentials", fake_cg)
    monkeypatch.setattr(ag, "resolve_runtime_credentials", unused_ag)

    ep = SimpleNamespace(base_url=_CHATGPT_BASE, api_key=None, provider_auth_id="auth-cg")
    base, key = endpoint_resolver.resolve_endpoint_runtime(ep, owner="bob")
    assert (base, key) == (_CHATGPT_BASE, "tok-cg")
    assert calls == [("chatgpt", "auth-cg", "bob")]


def test_resolve_endpoint_runtime_static_endpoint_is_unchanged():
    ep = SimpleNamespace(
        base_url="https://api.example.com/v1", api_key="sk-static", provider_auth_id=None)
    assert endpoint_resolver.resolve_endpoint_runtime(ep, owner="alice") == (
        "https://api.example.com/v1", "sk-static")


# ── 6. Device-flow routes over an isolated temp SQLite DB ─────────────────────

def _seed_auth(factory, owner, auth_id, ep_id, label):
    with factory() as db:
        db.add(ProviderAuthSession(
            id=auth_id, provider=_PROVIDER, owner=owner, label=label,
            base_url=_AG_BASE, access_token="OLD-AT", refresh_token="OLD-RT",
            auth_mode=ag._encode_auth_metadata(
                project_id="proj-old", expires_at_ms=0, email="old@example.com"),
        ))
        db.add(ModelEndpoint(
            id=ep_id, name=label, base_url=_AG_BASE, model_type="llm",
            endpoint_kind="api", owner=owner, provider_auth_id=auth_id,
            is_enabled=True, supports_tools=True,
        ))
        db.commit()


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """Hermetic route environment: temp SQLite DB, fake callback listener,
    mocked token exchange / project discovery / model fetch, controllable clock
    so the 2s poll throttle never slows the suite down."""
    ars._LISTENERS_BY_STATE.clear()
    monkeypatch.setattr(ag, "ANTIGRAVITY_OAUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(ag, "ANTIGRAVITY_OAUTH_CLIENT_SECRET", "test-client-secret")
    clock = {"now": 1_000.0}
    store = PendingDeviceFlowStore(time_func=lambda: clock["now"])
    monkeypatch.setattr(ars, "_DEVICE_FLOW_STORE", store)

    listeners = {}

    class FakeListener:
        def __init__(self, expected_state, redirect_uri=None):
            self.expected_state = expected_state
            self._outcome = None
            self.stopped = False
            listeners[expected_state] = self

        def start(self):
            return True

        def stop(self):
            self.stopped = True

        def pop_outcome(self):
            outcome, self._outcome = self._outcome, None
            return outcome, None

        def deliver(self, code, state):
            self._outcome = (code, state)

    monkeypatch.setattr(ag, "LocalOAuthCallbackListener", FakeListener)

    exchange_calls = []

    def fake_exchange(code, verifier, timeout=20.0):
        exchange_calls.append((code, verifier))
        return {
            "access_token": "AT-NEW", "refresh_token": "RT-NEW",
            "expires_in": 3600,
            "expires_at_ms": int((time.time() + 3600) * 1000),
            "token_type": "Bearer", "scope": "", "id_token": "",
        }

    monkeypatch.setattr(ag, "exchange_authorization_code", fake_exchange)
    monkeypatch.setattr(ag, "discover_project_id", lambda token, timeout=15.0: "proj-test")
    monkeypatch.setattr(ag, "fetch_user_email", lambda token, timeout=10.0: "dev@example.com")
    monkeypatch.setattr(
        ag, "fetch_available_models", lambda token, timeout=12.0: list(_MODELS))

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(ars, "SessionLocal", factory)

        users = {"name": "alice"}
        app = FastAPI()
        app.state.auth_manager = SimpleNamespace(
            is_configured=True, is_admin=lambda user: user in {"alice", "bob"})

        @app.middleware("http")
        async def _inject_user(request, call_next):
            request.state.current_user = users["name"]
            return await call_next(request)

        app.include_router(ars.setup_antigravity_subscription_routes())

        env = SimpleNamespace(
            store=store, clock=clock, listeners=listeners, factory=factory,
            users=users, exchange_calls=exchange_calls,
        )
        with TestClient(app) as client:
            env.client = client
            try:
                yield env
            finally:
                ars._LISTENERS_BY_STATE.clear()


def _start(env, **form):
    resp = env.client.post("/api/antigravity-subscription/device/start", data=form)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_device_start_returns_poll_id_and_google_auth_url(flow_env):
    env = flow_env
    out = _start(env, label="work")
    assert out["mode"] == "connect"
    assert out["account_label"] == "work"
    assert out["poll_id"]
    assert out["interval"] == 2
    assert out["expires_in"] == 900
    assert out["redirect_uri"] == ag.ANTIGRAVITY_OAUTH_REDIRECT_URI
    assert out["local_listener_active"] is True

    auth_url = out["verification_uri"]
    assert auth_url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    qs = parse_qs(urlparse(auth_url).query)
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["redirect_uri"] == [ag.ANTIGRAVITY_OAUTH_REDIRECT_URI]

    pending = env.store.get_payload(out["poll_id"])
    state = pending["state"]
    assert state in env.listeners
    assert env.listeners[state].expected_state == state
    # The pending payload carries no provider credentials.
    blob = json.dumps(pending)
    assert "access_token" not in blob and "refresh_token" not in blob


def test_device_complete_provisions_auth_session_and_endpoint(flow_env):
    env = flow_env
    out = _start(env, label="work")
    poll_id = out["poll_id"]
    pending = env.store.get_payload(poll_id)

    # While the user is still authenticating elsewhere, the client polls:
    # the flow is pending and nothing is provisioned yet.
    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    env.clock["now"] += 5  # pass the 2s poll throttle window before the next poll

    resp = env.client.post("/api/antigravity-subscription/device/complete", data={
        "poll_id": poll_id,
        "callback_url": f"http://localhost:51121/oauth-callback?code=CODE-1&state={pending['state']}",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "authorized"
    ep = body["endpoint"]
    assert ep["name"] == "Antigravity · work"
    assert ep["account_label"] == "work"
    assert ep["base_url"] == _AG_BASE
    assert ep["models"] == _MODELS
    assert ep["reconnected"] is False

    assert len(env.exchange_calls) == 1
    assert env.exchange_calls[0][0] == "CODE-1"
    assert env.exchange_calls[0][1] == pending["verifier"]

    with env.factory() as db:
        auth = db.query(ProviderAuthSession).one()
        ep_row = db.query(ModelEndpoint).one()
        assert auth.provider == _PROVIDER
        assert auth.owner == "alice"
        assert auth.label == "Antigravity · work"
        assert auth.base_url == _AG_BASE
        assert auth.access_token == "AT-NEW"
        assert auth.refresh_token == "RT-NEW"
        meta = json.loads(auth.auth_mode)
        assert meta["project_id"] == "proj-test"
        assert meta["email"] == "dev@example.com"

        assert ep_row.id == ep["id"]
        assert ep_row.name == "Antigravity · work"
        assert ep_row.base_url == _AG_BASE
        assert ep_row.owner == "alice"
        assert ep_row.provider_auth_id == auth.id
        assert ep_row.api_key is None
        assert ep_row.supports_tools is True
        assert ep_row.endpoint_kind == "api"
        assert ep_row.model_type == "llm"
        assert ep_row.model_refresh_mode == "manual"
        assert ep_row.is_enabled is True
        assert json.loads(ep_row.cached_models) == _MODELS

    # The next poll after a successful complete replays the endpoint cached by
    # the completed-flow registry: authorized with the exact provisioned
    # endpoint and no second token exchange (no double provisioning).
    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp.status_code == 200, resp.text
    poll_body = resp.json()
    assert poll_body["status"] == "authorized"
    assert poll_body["endpoint"] == body["endpoint"]
    assert len(env.exchange_calls) == 1

    # The authorized poll consumed the poll id, so a third poll 404s instead
    # of provisioning a second account.
    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp.status_code == 404
    with env.factory() as db:
        assert db.query(ProviderAuthSession).count() == 1
        assert db.query(ModelEndpoint).count() == 1


def test_device_poll_pending_then_authorized_exactly_once(flow_env):
    env = flow_env
    out = _start(env)
    poll_id = out["poll_id"]
    state = env.store.get_payload(poll_id)["state"]

    # First poll before the user completes: pending.
    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"

    # The browser callback lands on the local listener.
    env.listeners[state].deliver("CODE-POLL", state)
    env.clock["now"] += 5  # pass the 2s poll throttle window

    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "authorized"
    # No explicit label: the default derives from the account email local part.
    assert body["endpoint"]["name"] == "Antigravity · dev"
    assert body["endpoint"]["account_label"] == "dev"
    assert env.listeners[state].stopped is True

    # Poll-race protection: the poll id is consumed after authorization, so a
    # repeat poll 404s instead of provisioning a second account.
    resp2 = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": poll_id})
    assert resp2.status_code == 404
    assert len(env.exchange_calls) == 1
    with env.factory() as db:
        assert db.query(ProviderAuthSession).count() == 1
        assert db.query(ModelEndpoint).count() == 1
        ep_row = db.query(ModelEndpoint).one()
        assert ep_row.supports_tools is True
        assert ep_row.provider_auth_id == db.query(ProviderAuthSession).one().id


def test_device_complete_rejects_state_mismatch_and_creates_nothing(flow_env):
    env = flow_env
    out = _start(env)
    resp = env.client.post("/api/antigravity-subscription/device/complete", data={
        "poll_id": out["poll_id"],
        "callback_url": "http://localhost:51121/oauth-callback?code=CODE&state=WRONG",
    })
    assert resp.status_code == 400
    assert env.exchange_calls == []
    with env.factory() as db:
        assert db.query(ProviderAuthSession).count() == 0
        assert db.query(ModelEndpoint).count() == 0


def test_device_complete_unknown_poll_id_is_404(flow_env):
    env = flow_env
    resp = env.client.post("/api/antigravity-subscription/device/complete", data={
        "poll_id": "deadbeef",
        "callback_url": "http://localhost:51121/oauth-callback?code=x",
    })
    assert resp.status_code == 404


def test_poll_from_different_owner_is_rejected(flow_env):
    env = flow_env
    out = _start(env)  # flow belongs to alice
    env.users["name"] = "bob"
    env.clock["now"] += 5
    resp = env.client.post(
        "/api/antigravity-subscription/device/poll", data={"poll_id": out["poll_id"]})
    assert resp.status_code == 403
    assert "different user" in resp.json()["detail"]


def test_device_start_rejects_duplicate_label(flow_env):
    env = flow_env
    _seed_auth(env.factory, "alice", "auth-seed", "ep-seed", "Antigravity · work")
    resp = env.client.post(
        "/api/antigravity-subscription/device/start", data={"label": "WORK"})
    assert resp.status_code == 409


def test_reconnect_updates_existing_rows_without_duplicating(flow_env):
    env = flow_env
    _seed_auth(env.factory, "alice", "auth-seed", "ep-seed", "Antigravity · work")
    out = _start(env, reconnect_auth_id="auth-seed", reconnect_endpoint_id="ep-seed")
    assert out["mode"] == "reconnect"
    state = env.store.get_payload(out["poll_id"])["state"]
    resp = env.client.post("/api/antigravity-subscription/device/complete", data={
        "poll_id": out["poll_id"],
        "callback_url": f"http://localhost:51121/oauth-callback?code=CODE-R&state={state}",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "authorized"
    assert body["endpoint"]["reconnected"] is True
    assert body["endpoint"]["provider_auth_id"] == "auth-seed"

    with env.factory() as db:
        assert db.query(ProviderAuthSession).count() == 1
        assert db.query(ModelEndpoint).count() == 1
        auth = db.query(ProviderAuthSession).one()
        assert auth.id == "auth-seed"
        assert auth.access_token == "AT-NEW"
        assert auth.refresh_token == "RT-NEW"
        ep_row = db.query(ModelEndpoint).one()
        assert ep_row.id == "ep-seed"
        assert ep_row.provider_auth_id == "auth-seed"
        assert ep_row.supports_tools is True


def test_reconnect_for_another_owner_is_rejected(flow_env):
    env = flow_env
    _seed_auth(env.factory, "alice", "auth-seed", "ep-seed", "Antigravity · work")
    env.users["name"] = "bob"
    resp = env.client.post(
        "/api/antigravity-subscription/device/start",
        data={"reconnect_auth_id": "auth-seed"})
    assert resp.status_code == 404


# ── 7. Frontend modules (Node-driven, skipped without node) ───────────────────

_DEVICE_FLOW_JS = _REPO / "static" / "js" / "providerDeviceFlow.js"
_USAGE_JS = _REPO / "static" / "js" / "chatgptSubscriptionUsage.js"
node_required = pytest.mark.skipif(
    not shutil.which("node"), reason="node not on PATH")


def _run_node(script: str):
    proc = subprocess.run(
        ["node", "--input-type=module"], input=script, capture_output=True,
        text=True, cwd=str(_REPO), timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@node_required
def test_provider_device_flow_registry_has_antigravity_subscription():
    script = f"""
      import {{ PROVIDER_DEVICE_FLOWS }} from '{_DEVICE_FLOW_JS.as_posix()}';
      const cfg = PROVIDER_DEVICE_FLOWS['antigravity-subscription'];
      console.log(JSON.stringify({{
        label: cfg.label,
        startUrl: cfg.startUrl,
        pollUrl: cfg.pollUrl,
        completeUrl: cfg.completeUrl,
        authUrl: cfg.authUrl({{ verification_uri: 'https://accounts.google.com/x?state=abc' }}),
        chatgptStartUrl: PROVIDER_DEVICE_FLOWS['chatgpt-subscription'].startUrl,
      }}));
    """
    out = _run_node(script)
    assert out == {
        "label": "Google Antigravity",
        "startUrl": "/api/antigravity-subscription/device/start",
        "pollUrl": "/api/antigravity-subscription/device/poll",
        "completeUrl": "/api/antigravity-subscription/device/complete",
        "authUrl": "https://accounts.google.com/x?state=abc",
        "chatgptStartUrl": "/api/chatgpt-subscription/device/start",
    }


@node_required
def test_usage_module_antigravity_endpoint_helpers():
    script = f"""
      import {{ isAntigravitySubscriptionEndpoint, accountTitle,
               isChatgptSubscriptionEndpoint }} from '{_USAGE_JS.as_posix()}';
      console.log(JSON.stringify({{
        agTrue: isAntigravitySubscriptionEndpoint({{ provider: 'antigravity-subscription', provider_auth_id: 'a1' }}),
        agNeedsAuthId: isAntigravitySubscriptionEndpoint({{ provider: 'antigravity-subscription' }}),
        agRejectsChatgpt: isAntigravitySubscriptionEndpoint({{ provider: 'chatgpt-subscription', provider_auth_id: 'c1' }}),
        agNullSafe: isAntigravitySubscriptionEndpoint(null),
        chatgptStillWorks: isChatgptSubscriptionEndpoint({{ provider: 'chatgpt-subscription', provider_auth_id: 'c1' }}),
        titleLabel: accountTitle({{ provider: 'antigravity-subscription', provider_auth_id: 'a1', account_label: 'work' }}),
        titleName: accountTitle({{ provider: 'antigravity-subscription', provider_auth_id: 'a1', name: 'Antigravity · home' }}),
        titleFallback: accountTitle({{ provider: 'antigravity-subscription', provider_auth_id: 'a1' }}),
        chatgptTitle: accountTitle({{ provider: 'chatgpt-subscription', provider_auth_id: 'c1', account_label: 'codex00' }}),
        emptyTitle: accountTitle(null),
      }}));
    """
    out = _run_node(script)
    assert out == {
        "agTrue": True,
        "agNeedsAuthId": False,
        "agRejectsChatgpt": False,
        "agNullSafe": False,
        "chatgptStillWorks": True,
        "titleLabel": "Antigravity · work",
        "titleName": "Antigravity · home",
        "titleFallback": "Antigravity Subscription",
        "chatgptTitle": "ChatGPT · codex00",
        "emptyTitle": "",
    }


# ── 8. Cloud Code platform metadata & context window resolution ────────────────

def test_platform_user_agent_pins_current_cli_version():
    ua = ag.platform_user_agent()
    assert ua.startswith("antigravity/cli/1.5.32 ")
    assert "aidev_client" in ua
    assert "auth_method=consumer" in ua


def test_endpoint_cost_tracked_false_for_antigravity_routes():
    # Both the stored query-free stream URL and the legacy ``?alt=sse`` form
    # are subscription routes: token cost must not be tracked for them.
    assert endpoint_resolver.endpoint_cost_tracked(
        f"{_CLOUDCODE_BASE}/v1internal:streamGenerateContent") is False
    assert endpoint_resolver.endpoint_cost_tracked(
        f"{_CLOUDCODE_BASE}/v1internal:streamGenerateContent?alt=sse") is False
    assert endpoint_resolver.endpoint_cost_tracked(
        "https://daily-cloudcode-pa.googleapis.com/antigravity") is False
    # A generic global API host is still cost-tracked.
    assert endpoint_resolver.endpoint_cost_tracked(
        "https://api.example.com/v1/chat/completions") is True


def test_max_allowed_output_tokens_and_thinking_tags():
    assert ag._max_allowed_output_tokens("gemini-4-neon-high") == 262144
    assert ag._max_allowed_output_tokens("gemini-4-carbon-low") == 262144
    assert ag._max_allowed_output_tokens("claude-opus-5-5-high") == 128000
    assert ag._max_allowed_output_tokens("claude-sonnet-5-5-medium") == 128000
    assert ag._max_allowed_output_tokens("gpt-5.2-codex") == 65536
    assert ag._model_encodes_thinking_level("gemini-4-neon-xhigh") is True
    assert ag._model_encodes_thinking_level("claude-opus-5-5-high") is True
    assert ag._model_encodes_thinking_level("gemini-3.1-pro") is False


def test_fetch_available_models_hides_internal_and_unlabeled(monkeypatch):
    payload = {"models": {
        "gemini-4-neon-xhigh": {"displayName": "Gemini 4 Neon XHigh"},
        "gemini-4-neon-high": {"displayName": "Gemini 4 Neon High"},
        "gemini-4-carbon-low": {"displayName": "Gemini 4 Carbon Low"},
        "gemini-4-hydrogen-medium": {"displayName": "Gemini 4 Hydrogen Medium"},
        "claude-opus-5-5-high": {"displayName": "Claude Opus 5.5 High"},
        "claude-sonnet-5-5-medium": {"displayName": "Claude Sonnet 5.5 Medium"},
        "gemini-3-flash-low": {"displayName": "Gemini 3 Flash Low"},
        # Internal variants stay hidden while labeled models exist.
        "gemini-4-hydrogen-sonar": {"displayName": None, "isInternal": True},
        "gemini-3.8-flash-tiered": {"isInternal": True},
        # Blank display name on a labeled family: hidden too.
        "gemini-3.1-pro-high": {"displayName": "   "},
    }}
    monkeypatch.setattr(
        ag, "fetch_available_models_payload", lambda token, timeout=12.0: payload)
    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    try:
        models = ag.fetch_available_models("tok-ag")
        catalog = dict(ag.ANTIGRAVITY_MODEL_CATALOG_CACHE)
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    assert models == [
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-low",
        "gemini-4-hydrogen-medium",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-medium",
        "gemini-3-flash-low",
    ]
    assert "gemini-4-hydrogen-sonar" not in models
    assert "gemini-3.8-flash-tiered" not in models
    assert "gemini-3.1-pro-high" not in models
    # -xhigh variants advertise the xhigh reasoning level by default.
    assert catalog["gemini-4-neon-xhigh"] == {
        "default_reasoning_level": "xhigh",
        "supported_reasoning_levels": ["low", "medium", "high", "xhigh"],
        "display_name": "Gemini 4 Neon XHigh",
    }
    assert catalog["gemini-4-neon-high"]["default_reasoning_level"] == "high"
    # flash models keep the legacy none/low/medium/high ladder.
    assert catalog["gemini-3-flash-low"][
        "supported_reasoning_levels"] == ["none", "low", "medium", "high"]


def test_fetch_available_models_keeps_stub_entries_without_display_names(monkeypatch):
    # No entry carries a displayName: unlabeled models — including bare {}
    # stub maps — must survive instead of being filtered out, and the catalog
    # falls back to the model id as a synthetic display name.
    payload = {"models": {
        "claude-opus-5-5-high": {},
        "gemini-4-neon-high": {},
        "gemini-4-carbon-low": {"displayName": None},
    }}
    monkeypatch.setattr(
        ag, "fetch_available_models_payload", lambda token, timeout=12.0: payload)
    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    try:
        models = ag.fetch_available_models("tok-ag")
        catalog = dict(ag.ANTIGRAVITY_MODEL_CATALOG_CACHE)
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    assert models == [
        "gemini-4-neon-high",
        "gemini-4-carbon-low",
        "claude-opus-5-5-high",
    ]
    assert catalog["gemini-4-neon-high"]["display_name"] == "gemini-4-neon-high"
    assert catalog["gemini-4-carbon-low"]["display_name"] == "gemini-4-carbon-low"


def test_model_context_resolves_antigravity_stream_urls_without_query():
    import src.model_context as model_context

    plain = f"{_CLOUDCODE_BASE}/v1internal:streamGenerateContent"
    legacy_sse = f"{plain}?alt=sse"
    model_context._context_cache.clear()
    try:
        for url in (plain, legacy_sse):
            # Neither stored form may raise ValueError; the known-table
            # windows win over the bare DEFAULT_CONTEXT fallback.
            assert model_context.get_context_length_known(
                url, "gemini-4-neon-high") == (1048576, True)
            assert model_context.get_context_length(url, "gemini-4-neon-high") == 1048576
            assert model_context.get_context_length_known(
                url, "claude-opus-5-5-high") == (1000000, True)
            assert model_context.get_context_length(url, "claude-opus-5-5-high") == 1000000
    finally:
        model_context._context_cache.clear()


def test_resolve_effective_context_accepts_legacy_sse_query_url():
    from src.agent_runtime import context_resolution

    resolution = asyncio.run(context_resolution.resolve_effective_context(
        f"{_CLOUDCODE_BASE}/v1internal:streamGenerateContent?alt=sse",
        "gemini-4-neon-high",
    ))
    assert resolution.effective == 1048576
    assert resolution.budget_limit == 1048576

# ── Antigravity CLI release resolution (src/antigravity_releases.py) ─────────


class _FakeReleasesResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _install_fake_releases_get(monkeypatch, outcome):
    """Patch httpx.get for release fetches; returns the call ledger."""
    import httpx as _httpx

    import src.antigravity_releases as ag_rel

    calls = []

    def fake_get(url, *args, **kwargs):
        calls.append((url, kwargs))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(_httpx, "get", fake_get)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_USER_AGENT_VERSION", raising=False)
    ag_rel.clear_release_version_cache()
    return calls


def test_parse_semver_variants():
    import src.antigravity_releases as ag_rel

    assert ag_rel.parse_semver("1.5.32") == (1, 5, 32)
    assert ag_rel.parse_semver("v16.49") == (16, 49)
    assert ag_rel.parse_semver("V2.0") == (2, 0)
    assert ag_rel.parse_semver("1.2.3-beta.1") == (1, 2, 3)
    assert ag_rel.parse_semver("1.2.3+build.5") == (1, 2, 3)
    assert ag_rel.parse_semver(" 1.5.32 ") == (1, 5, 32)
    for bad in ("", "v", "V", "abc", "1.x.3", "1..2", "-1", None, 16, 1.5):
        assert ag_rel.parse_semver(bad) is None


def test_pick_higher_version_semver_comparison():
    import src.antigravity_releases as ag_rel

    # 16.49 zero-pads against 1.5.32 → (16, 49, 0) > (1, 5, 32).
    assert ag_rel.pick_higher_version("16.49") == "16.49"
    assert ag_rel.pick_higher_version("v16.49") == "16.49"
    assert ag_rel.pick_higher_version("1.5.33") == "1.5.33"
    # Older or equal remote versions keep the fallback.
    assert ag_rel.pick_higher_version("1.5.30") == "1.5.32"
    assert ag_rel.pick_higher_version("1.5.32") == "1.5.32"
    assert ag_rel.pick_higher_version("1.5.3") == "1.5.32"
    # Invalid inputs fall back.
    assert ag_rel.pick_higher_version("nonsense") == "1.5.32"
    assert ag_rel.pick_higher_version(None) == "1.5.32"
    assert ag_rel.pick_higher_version("") == "1.5.32"
    assert ag_rel.pick_higher_version("16.49", fallback="20.0") == "20.0"


def test_resolve_cli_version_newer_remote_updates_user_agent_and_caches(monkeypatch):
    import httpx as _httpx

    import src.antigravity_releases as ag_rel

    calls = _install_fake_releases_get(
        monkeypatch,
        _FakeReleasesResponse(200, {"latest": {"cli": {"version": "16.49"}}}),
    )
    assert ag_rel.resolve_antigravity_cli_version() == "16.49"
    assert "antigravity/cli/16.49" in ag.platform_user_agent()
    # Second resolve + user-agent build are served from the TTL cache.
    assert ag_rel.resolve_antigravity_cli_version() == "16.49"
    assert "antigravity/cli/16.49" in ag.platform_user_agent()
    assert len(calls) == 1
    assert calls[0][0] == ag_rel.ANTIGRAVITY_RELEASES_URL


def test_resolve_cli_version_older_remote_keeps_fallback(monkeypatch):
    import src.antigravity_releases as ag_rel

    calls = _install_fake_releases_get(
        monkeypatch,
        _FakeReleasesResponse(200, {"latest": {"cli": {"version": "1.5.30"}}}),
    )
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert "antigravity/cli/1.5.32" in ag.platform_user_agent()
    assert len(calls) == 1


def test_resolve_cli_version_network_error_falls_back_with_backoff_cache(monkeypatch):
    import httpx as _httpx

    import src.antigravity_releases as ag_rel

    calls = _install_fake_releases_get(
        monkeypatch, _httpx.ConnectError("releases endpoint unreachable"),
    )
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    # Backoff cache: the next call must not hit the network again.
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert "antigravity/cli/1.5.32" in ag.platform_user_agent()
    assert len(calls) == 1


def test_resolve_cli_version_non_200_and_bad_json_back_off(monkeypatch):
    import src.antigravity_releases as ag_rel

    calls = _install_fake_releases_get(monkeypatch, _FakeReleasesResponse(503, None))
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert len(calls) == 1

    calls2 = _install_fake_releases_get(
        monkeypatch, _FakeReleasesResponse(200, {"latest": {"cli": {}}}),
    )
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert len(calls2) == 1


def test_resolve_cli_version_env_override_skips_network(monkeypatch):
    import src.antigravity_releases as ag_rel

    calls = _install_fake_releases_get(
        monkeypatch,
        _FakeReleasesResponse(200, {"latest": {"cli": {"version": "16.49"}}}),
    )
    monkeypatch.setenv("ANTIGRAVITY_USER_AGENT_VERSION", "9.9.9")
    assert ag_rel.resolve_antigravity_cli_version() == "9.9.9"
    assert "antigravity/cli/9.9.9" in ag.platform_user_agent()
    assert calls == []


def test_resolve_cli_version_pytest_guard_skips_network(monkeypatch):
    import src.antigravity_releases as ag_rel

    calls = []
    monkeypatch.setattr(
        ag_rel.httpx, "get", lambda *args, **kwargs: calls.append(args),
    )
    monkeypatch.delenv("ANTIGRAVITY_USER_AGENT_VERSION", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_antigravity_subscription.py::guard")
    ag_rel.clear_release_version_cache()
    assert ag_rel.resolve_antigravity_cli_version() == "1.5.32"
    assert calls == []
    # force_refresh explicitly bypasses the pytest guard.
    assert ag_rel.resolve_antigravity_cli_version(force_refresh=True) == "1.5.32"
    assert len(calls) == 1


def test_extract_catalog_model_limits():
    import src.antigravity_releases as ag_rel

    assert ag_rel.extract_catalog_model_limits({
        "displayName": "Aurora 5 Pro",
        "maxTokens": 2097152,
        "maxOutputTokens": 131072,
    }) == {"context_window": 2097152, "max_output_tokens": 131072}
    assert ag_rel.extract_catalog_model_limits({"maxOutputTokens": 4096}) == {
        "max_output_tokens": 4096,
    }
    # Non-positive / bool / non-int / missing values are omitted.
    assert ag_rel.extract_catalog_model_limits({
        "maxTokens": True, "maxOutputTokens": 0,
    }) == {}
    assert ag_rel.extract_catalog_model_limits({"maxTokens": -5, "maxOutputTokens": 1.5}) == {}
    assert ag_rel.extract_catalog_model_limits(None) == {}
    assert ag_rel.extract_catalog_model_limits("not-a-dict") == {}


# ── Dynamic catalog limits for unknown future models ─────────────────────────


_AURORA_INFO = {
    "displayName": "Aurora 5 Pro",
    "maxTokens": 2097152,
    "maxOutputTokens": 131072,
}


def test_fetch_available_models_accepts_unknown_future_model_with_limits(monkeypatch):
    payload = {"models": {
        "aurora-5-pro": dict(_AURORA_INFO),
        "gemini-3.1-pro-high": {"displayName": "Gemini 3.1 Pro"},
        "tab_internal": {"displayName": "Tab"},
        "claude-sonnet-4-6": {"displayName": "Removed"},
    }}
    monkeypatch.setattr(
        ag, "fetch_available_models_payload",
        lambda token, timeout=12.0, **kwargs: payload,
    )
    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
    try:
        models = ag.fetch_available_models("test-token")
        assert "aurora-5-pro" in models
        assert "gemini-3.1-pro-high" in models
        assert "tab_internal" not in models
        assert "claude-sonnet-4-6" not in models
        # Advertised limits land in the catalog cache and drive the cap.
        entry = ag.get_antigravity_model_metadata("aurora-5-pro")
        assert entry is not None
        assert entry["context_window"] == 2097152
        assert entry["max_output_tokens"] == 131072
        assert ag._max_allowed_output_tokens("aurora-5-pro") == 131072
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()


def test_model_context_uses_antigravity_catalog_window_for_unknown_model():
    import src.model_context as model_context

    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE["aurora-5-pro"] = {
        "display_name": "Aurora 5 Pro",
        "context_window": 2097152,
        "max_output_tokens": 131072,
    }
    model_context._context_cache.clear()
    try:
        assert model_context.get_context_length_known(
            _AG_BASE, "aurora-5-pro") == (2097152, True)
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
        model_context._context_cache.clear()


def test_resolve_effective_context_uses_antigravity_catalog_window():
    from src.agent_runtime import context_resolution

    ag.ANTIGRAVITY_MODEL_CATALOG_CACHE["aurora-5-pro"] = {
        "display_name": "Aurora 5 Pro",
        "context_window": 2097152,
        "max_output_tokens": 131072,
    }
    context_resolution.clear_probe_cache()
    try:
        resolution = asyncio.run(context_resolution.resolve_effective_context(
            _AG_BASE, "aurora-5-pro",
        ))
        assert resolution.effective == 2097152
    finally:
        ag.ANTIGRAVITY_MODEL_CATALOG_CACHE.clear()
        context_resolution.clear_probe_cache()


# ---------------------------------------------------------------------------
# Periodic endpoint catalog refresh (src.antigravity_releases)
# ---------------------------------------------------------------------------


def test_refresh_endpoint_models_persists_new_catalog_and_caches_24h_ttl(tmp_path, monkeypatch):
    """A successful refresh rewrites cached_models and arms the 24 h TTL;
    a second call inside the TTL is a no-op that touches no credentials."""
    import core.database as database

    import src.antigravity_releases as ag_rel

    ledger = {"creds": 0, "models": 0}

    def fake_creds(auth_id, owner=None, **kwargs):
        ledger["creds"] += 1
        return {"api_key": "token-" + auth_id}

    def fake_models(access_token, timeout=12.0):
        ledger["models"] += 1
        return ["gemini-3-pro", "claude-sonnet-4.5"]

    monkeypatch.setattr(ag, "resolve_runtime_credentials", fake_creds)
    monkeypatch.setattr(ag, "fetch_available_models", fake_models)
    ag_rel.clear_catalog_refresh_cache()

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        db = factory()
        db.add(
            ModelEndpoint(
                id="ag-catalog-ep",
                name="Antigravity Subscription",
                base_url=_AG_BASE,
                provider_auth_id="auth-1",
                cached_models="[]",
            )
        )
        db.commit()
        db.close()

        before = time.monotonic()
        result = ag_rel.refresh_antigravity_endpoint_models("ag-catalog-ep")
        after = time.monotonic()
        assert result == ["gemini-3-pro", "claude-sonnet-4.5"]
        assert ledger == {"creds": 1, "models": 1}

        db = factory()
        ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == "ag-catalog-ep").one()
        assert json.loads(ep.cached_models) == ["gemini-3-pro", "claude-sonnet-4.5"]
        db.close()

        next_allowed = ag_rel._catalog_sync_next["ag-catalog-ep"]
        assert before + 86300 < next_allowed <= after + ag_rel._CATALOG_SYNC_TTL_SECONDS

        # Inside the TTL: skipped without re-resolving credentials or fetching.
        assert ag_rel.refresh_antigravity_endpoint_models("ag-catalog-ep") is None
        assert ledger == {"creds": 1, "models": 1}


def test_refresh_endpoint_models_backs_off_on_errors_without_raising(tmp_path, monkeypatch):
    """Credential/catalog failures swallow the exception, return None, and
    arm the short error backoff instead of the 24 h success TTL."""
    import core.database as database

    import src.antigravity_releases as ag_rel

    def exploding_creds(auth_id, owner=None, **kwargs):
        raise RuntimeError("oauth exploded")

    monkeypatch.setattr(ag, "resolve_runtime_credentials", exploding_creds)
    ag_rel.clear_catalog_refresh_cache()

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        db = factory()
        db.add(
            ModelEndpoint(
                id="ag-catalog-ep-broken",
                name="Antigravity Subscription",
                base_url=_AG_BASE,
                provider_auth_id="auth-2",
            )
        )
        db.commit()
        db.close()

        before = time.monotonic()
        result = ag_rel.refresh_antigravity_endpoint_models("ag-catalog-ep-broken")
        after = time.monotonic()
        assert result is None

        next_allowed = ag_rel._catalog_sync_next["ag-catalog-ep-broken"]
        assert before + 1700 < next_allowed <= after + ag_rel._CATALOG_SYNC_ERROR_BACKOFF_SECONDS
        # Short error backoff, decisively not the 24 h success TTL.
        assert next_allowed - before < ag_rel._CATALOG_SYNC_TTL_SECONDS / 2
