"""Offline tests for src/free_image_providers.py and its do_generate_image wiring.

All network access is mocked by patching ``httpx.AsyncClient`` — no test ever
talks to Pollinations, Cloudflare, or any other host. The do_generate_image
integration test additionally mocks ``generate_free_image_bytes`` itself and
runs incognito so nothing is written to the gallery database or disk.
"""
import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import ai_interaction, free_image_providers, settings
from src.free_image_providers import (
    FREE_IMAGE_MODEL_CHOICES,
    generate_free_image_bytes,
    is_free_image_model,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-image-payload"


def _mock_response(status_code=200, content=b"", headers=None, json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.headers = headers if headers is not None else {}
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no JSON body")
    return resp


def _patch_async_client(get_resp=None, post_resp=None):
    """Patch httpx.AsyncClient so ``async with httpx.AsyncClient(...) as client``
    yields a mock client whose .get/.post are AsyncMocks.

    Returns (patcher, client_mock).
    """
    client = MagicMock()
    if get_resp is not None:
        client.get = AsyncMock(return_value=get_resp)
    if post_resp is not None:
        client.post = AsyncMock(return_value=post_resp)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=None)
    return patch("httpx.AsyncClient", return_value=cm), client


# ---------------------------------------------------------------------------
# FREE_IMAGE_MODEL_CHOICES / is_free_image_model
# ---------------------------------------------------------------------------

def test_free_image_model_choices_contract():
    assert FREE_IMAGE_MODEL_CHOICES == (
        ("pollinations:flux", "Pollinations (Free, no key) — flux"),
        ("pollinations:turbo", "Pollinations (Free, no key) — turbo"),
        ("cloudflare:@cf/black-forest-labs/flux-1-schnell", "Cloudflare Workers AI — FLUX.1 Schnell"),
        ("cloudflare:@cf/stabilityai/stable-diffusion-xl-base-1.0", "Cloudflare Workers AI — SDXL Base"),
    )
    assert all(isinstance(pair, tuple) and len(pair) == 2 for pair in FREE_IMAGE_MODEL_CHOICES)
    # Every built-in choice must be recognized as a free model.
    for spec, _label in FREE_IMAGE_MODEL_CHOICES:
        assert is_free_image_model(spec)


@pytest.mark.parametrize("spec", [
    "pollinations",
    "cloudflare",
    "pollinations:flux",
    "pollinations:turbo",
    "cloudflare:@cf/black-forest-labs/flux-1-schnell",
    "cloudflare:@cf/stabilityai/stable-diffusion-xl-base-1.0",
    "  POLLINATIONS:TURBO  ",   # normalized: strip + case-insensitive
    "Cloudflare:@cf/whatever",
])
def test_is_free_image_model_positive(spec):
    assert is_free_image_model(spec) is True


@pytest.mark.parametrize("spec", [
    None,
    "",
    "   ",
    "gpt-image-1",
    "openai/gpt-image-1",
    "dall-e-3",
    "pollinationsx",
    "cloudflare-x",
    "notpollinations:flux",
])
def test_is_free_image_model_negative(spec):
    assert is_free_image_model(spec) is False


# ---------------------------------------------------------------------------
# Pollinations provider
# ---------------------------------------------------------------------------

async def test_pollinations_builds_expected_url_and_returns_bytes():
    resp = _mock_response(status_code=200, content=b"pollinated-bytes",
                          headers={"content-type": "image/jpeg"})
    patcher, client = _patch_async_client(get_resp=resp)
    with patcher:
        result = await generate_free_image_bytes(
            "pollinations:turbo", "a serene lake at dawn", size="768x512")
    assert result == (b"pollinated-bytes", "pollinations:turbo")
    client.get.assert_awaited_once_with(
        "https://image.pollinations.ai/prompt/a%20serene%20lake%20at%20dawn"
        "?model=turbo&width=768&height=512&nologo=true")


async def test_pollinations_default_model_and_size(monkeypatch):
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(get_resp=resp)
    with patcher:
        result = await generate_free_image_bytes("pollinations", "hello world")
    assert result == (PNG_BYTES, "pollinations:flux")
    url = client.get.await_args.args[0]
    assert url == ("https://image.pollinations.ai/prompt/hello%20world"
                   "?model=flux&width=1024&height=1024&nologo=true")


@pytest.mark.parametrize("size,expected_w,expected_h", [
    ("768x512", 768, 512),
    ("banana", 1024, 1024),          # invalid -> fallback
    ("1024", 1024, 1024),            # missing H -> fallback
    ("99999x10", 4096, 64),          # clamped cleanly
    (None, 1024, 1024),
])
async def test_pollinations_size_parsing_and_clamping(size, expected_w, expected_h):
    resp = _mock_response(status_code=200, content=b"x",
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(get_resp=resp)
    with patcher:
        await generate_free_image_bytes("pollinations:flux", "p", size=size)
    url = client.get.await_args.args[0]
    assert f"width={expected_w}&height={expected_h}" in url


async def test_pollinations_client_is_configured_for_timeouts_and_redirects():
    resp = _mock_response(status_code=200, content=b"x",
                          headers={"content-type": "image/png"})
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=MagicMock(get=AsyncMock(return_value=resp)))
    client_cm.__aexit__ = AsyncMock(return_value=None)
    with patch("httpx.AsyncClient", return_value=client_cm) as mock_cls:
        await generate_free_image_bytes("pollinations:flux", "p")
    mock_cls.assert_called_once_with(timeout=90, follow_redirects=True)


async def test_pollinations_non_200_raises_value_error():
    resp = _mock_response(status_code=503, content=b"",
                          headers={"content-type": "text/plain"})
    patcher, _ = _patch_async_client(get_resp=resp)
    with patcher, pytest.raises(ValueError, match="HTTP 503"):
        await generate_free_image_bytes("pollinations:flux", "p")


async def test_pollinations_empty_body_raises_value_error():
    resp = _mock_response(status_code=200, content=b"",
                          headers={"content-type": "image/png"})
    patcher, _ = _patch_async_client(get_resp=resp)
    with patcher, pytest.raises(ValueError, match="empty or non-image"):
        await generate_free_image_bytes("pollinations:flux", "p")


async def test_pollinations_html_response_raises_value_error():
    resp = _mock_response(status_code=200, content=b"<html>rate limited</html>",
                          headers={"content-type": "text/html; charset=utf-8"})
    patcher, _ = _patch_async_client(get_resp=resp)
    with patcher, pytest.raises(ValueError, match="empty or non-image"):
        await generate_free_image_bytes("pollinations:flux", "p")


# ---------------------------------------------------------------------------
# Cloudflare Workers AI provider
# ---------------------------------------------------------------------------

CF_SDXL = "cloudflare:@cf/stabilityai/stable-diffusion-xl-base-1.0"
CF_SCHNELL = "cloudflare:@cf/black-forest-labs/flux-1-schnell"
CF_SETTINGS = {"cf_account_id": "acct123", "cf_api_token": "tok456"}


@pytest.mark.parametrize("creds,expected", [
    ({}, "account ID"),
    ({"cf_account_id": "acct123"}, "API token"),
    ({"cf_api_token": "tok456"}, "account ID"),
    (None, "account ID"),
])
async def test_cloudflare_missing_credentials_raises_value_error(monkeypatch, creds, expected):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    with pytest.raises(ValueError, match=expected):
        await generate_free_image_bytes(CF_SDXL, "p", settings=creds)


async def test_cloudflare_json_base64_response(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    image_b64 = base64.b64encode(PNG_BYTES).decode("ascii")
    resp = _mock_response(
        status_code=200,
        headers={"content-type": "application/json"},
        json_data={"success": True, "result": {"image": image_b64}},
    )
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await generate_free_image_bytes(CF_SDXL, "a red cube", settings=CF_SETTINGS)
    assert result == (PNG_BYTES, CF_SDXL)
    url, kwargs = client.post.await_args.args[0], client.post.await_args.kwargs
    assert url == ("https://api.cloudflare.com/client/v4/accounts/acct123/ai/run/"
                   "@cf/stabilityai/stable-diffusion-xl-base-1.0")
    assert kwargs["headers"] == {"Authorization": "Bearer tok456"}
    # SDXL/other models get a clean prompt-only payload (no num_steps).
    assert kwargs["json"] == {"prompt": "a red cube"}


async def test_cloudflare_schnell_sends_num_steps(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await generate_free_image_bytes(CF_SCHNELL, "schnell dog", settings=CF_SETTINGS)
    assert result == (PNG_BYTES, CF_SCHNELL)
    assert client.post.await_args.kwargs["json"] == {"prompt": "schnell dog", "num_steps": 4}


async def test_cloudflare_bare_spec_uses_schnell_default(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await generate_free_image_bytes("cloudflare", "default me", settings=CF_SETTINGS)
    assert result[1] == "cloudflare:@cf/black-forest-labs/flux-1-schnell"
    assert client.post.await_args.args[0].endswith("/ai/run/@cf/black-forest-labs/flux-1-schnell")


async def test_cloudflare_binary_png_response(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await generate_free_image_bytes(CF_SDXL, "binary please", settings=CF_SETTINGS)
    assert result == (PNG_BYTES, CF_SDXL)
    resp.json.assert_not_called()  # binary short-circuit avoids JSON parsing


async def test_cloudflare_http_error_raises_value_error(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    resp = _mock_response(status_code=429,
                          headers={"content-type": "application/json"},
                          json_data={"success": False, "errors": [{"message": "rate limited"}]})
    patcher, _ = _patch_async_client(post_resp=resp)
    with patcher, pytest.raises(ValueError, match="HTTP 429"):
        await generate_free_image_bytes(CF_SDXL, "p", settings=CF_SETTINGS)


async def test_cloudflare_missing_image_in_json_raises_value_error(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    resp = _mock_response(status_code=200,
                          headers={"content-type": "application/json"},
                          json_data={"success": True, "result": {}})
    patcher, _ = _patch_async_client(post_resp=resp)
    with patcher, pytest.raises(ValueError, match="did not include an image"):
        await generate_free_image_bytes(CF_SDXL, "p", settings=CF_SETTINGS)


async def test_cloudflare_env_var_fallback(monkeypatch):
    monkeypatch.delenv("CF_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CF_API_TOKEN", raising=False)
    monkeypatch.setenv("CF_ACCOUNT_ID", "env-acct")
    monkeypatch.setenv("CF_API_TOKEN", "env-tok")
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await generate_free_image_bytes(CF_SDXL, "env creds", settings=None)
    assert result == (PNG_BYTES, CF_SDXL)
    url, kwargs = client.post.await_args.args[0], client.post.await_args.kwargs
    assert "/accounts/env-acct/ai/run/" in url
    assert kwargs["headers"] == {"Authorization": "Bearer env-tok"}


async def test_cloudflare_settings_take_precedence_over_env(monkeypatch):
    monkeypatch.setenv("CF_ACCOUNT_ID", "env-acct")
    monkeypatch.setenv("CF_API_TOKEN", "env-tok")
    resp = _mock_response(status_code=200, content=PNG_BYTES,
                          headers={"content-type": "image/png"})
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        await generate_free_image_bytes(CF_SDXL, "p", settings=CF_SETTINGS)
    url, kwargs = client.post.await_args.args[0], client.post.await_args.kwargs
    assert "/accounts/acct123/ai/run/" in url
    assert kwargs["headers"] == {"Authorization": "Bearer tok456"}


# ---------------------------------------------------------------------------
# do_generate_image integration (incognito: no DB writes, no disk writes)
# ---------------------------------------------------------------------------

async def test_do_generate_image_pollinations_incognito(monkeypatch):
    calls = {}

    async def fake_generate(model_spec, prompt, *, size="1024x1024", settings=None):
        calls["args"] = (model_spec, prompt)
        calls["size"] = size
        calls["settings"] = settings
        return b"fake-free-image", "pollinations:flux"

    monkeypatch.setattr(free_image_providers, "generate_free_image_bytes", fake_generate)
    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True})
    monkeypatch.setattr(
        settings, "get_user_setting", lambda key, owner="", default=None: default)

    result = await ai_interaction.do_generate_image(
        json.dumps({"prompt": "a serene lake", "model": "pollinations:flux"}),
        incognito=True,
    )
    assert "error" not in result
    assert result["image_url"].startswith("data:image/png;base64,")
    assert base64.b64decode(result["image_url"].split(",", 1)[1]) == b"fake-free-image"
    assert result["image_model"] == "pollinations:flux"
    assert result["image_id"] is None
    assert result["image_prompt"] == "a serene lake"
    assert result["image_size"] == "1024x1024"
    # The provider received exactly the parsed prompt/model and the loaded settings.
    assert calls["args"] == ("pollinations:flux", "a serene lake")
    assert calls["settings"] == {"image_gen_enabled": True}


async def test_do_generate_image_free_provider_error_is_reported(monkeypatch):
    async def fake_generate(*args, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(free_image_providers, "generate_free_image_bytes", fake_generate)
    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True})
    monkeypatch.setattr(
        settings, "get_user_setting", lambda key, owner="", default=None: default)

    result = await ai_interaction.do_generate_image(
        "a cat\ncloudflare:@cf/black-forest-labs/flux-1-schnell", incognito=True)
    assert "error" in result
    assert "Image generation error" in result["error"]
    assert "provider exploded" in result["error"]


async def test_do_generate_image_unconfigured_model_falls_back_to_configured_free_provider(monkeypatch):
    """An unconfigured model_spec (e.g. "gpt-image-1") must not abort image
    generation when a free provider is configured via the ``image_model``
    setting: do_generate_image should fall back to pollinations:flux and
    return the generated image instead of an error."""
    def _unconfigured_resolve(spec, owner=None, model_type=None):
        raise ValueError(f"No endpoint found with image model '{spec}'.")

    calls = {}

    async def fake_generate(model_spec, prompt, *, size="1024x1024", settings=None):
        calls["args"] = (model_spec, prompt)
        return b"fallback-image-bytes", model_spec

    monkeypatch.setattr(ai_interaction, "_resolve_model", _unconfigured_resolve)
    monkeypatch.setattr(free_image_providers, "generate_free_image_bytes", fake_generate)
    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True})
    monkeypatch.setattr(
        settings, "get_user_setting",
        lambda key, owner="", default=None: "pollinations:flux" if key == "image_model" else default)

    result = await ai_interaction.do_generate_image(
        json.dumps({"prompt": "a red cube", "model": "gpt-image-1"}),
        incognito=True,
    )
    assert "error" not in result
    # The fallback must use the configured free provider, not the unconfigured spec.
    assert calls["args"] == ("pollinations:flux", "a red cube")
    assert result["image_model"] == "pollinations:flux"
    assert result["image_prompt"] == "a red cube"
    assert result["image_size"] == "1024x1024"
    assert result["image_id"] is None
    assert result["image_url"].startswith("data:image/png;base64,")
    assert base64.b64decode(result["image_url"].split(",", 1)[1]) == b"fallback-image-bytes"