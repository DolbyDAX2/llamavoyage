"""Offline tests for Antigravity image generation/editing.

Covers:
1. ``generate_antigravity_image`` — Cloud Code ``v1internal:generateContent``
   request shape (``responseModalities=["TEXT", "IMAGE"]``), base64
   ``inlineData.data`` decoding, input-image part ordering, and non-200 error
   mapping to ``ValueError``. All HTTP is mocked by patching
   ``httpx.AsyncClient`` — no test ever talks to Google.
2. ``do_generate_image`` / ``do_edit_image`` wiring in ``src.ai_interaction``:
   when ``_resolve_model`` resolves to an Antigravity endpoint, both must
   route through ``generate_antigravity_image`` (including the unconfigured
   ``gpt-image-1`` -> configured ``gemini-3.1-flash-image`` fallback).
   Routing tests run incognito so nothing touches the gallery DB or disk.
"""
import base64
import io
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import src.antigravity_subscription as ag
import src.settings as settings
from src import ai_interaction

AG_BASE = "https://daily-cloudcode-pa.googleapis.com"
# The chat URL shape _resolve_model/build_chat_url returns for Antigravity.
AG_CHAT_URL = f"{AG_BASE}/v1internal:streamGenerateContent"
AG_GEN_ENDPOINT = f"{AG_BASE}/v1internal:generateContent"

GENERATED_IMAGE_BYTES = b"\x89PNG\r\n\x1a\n" + b"generated-image-payload"
EDITED_IMAGE_BYTES = b"\x89PNG\r\n\x1a\n" + b"edited-image-payload"


def _png_bytes(width: int = 1, height: int = 1, color=(200, 30, 30)) -> bytes:
    """Minimal valid PNG file bytes (used for uploaded source images)."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _mock_response(status_code=200, json_data=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no JSON body")
    return resp


def _patch_async_client(post_resp=None):
    """Patch httpx.AsyncClient so ``async with httpx.AsyncClient(...) as client``
    yields a mock client whose .post is an AsyncMock. Returns (patcher, client).
    """
    client = MagicMock()
    if post_resp is not None:
        client.post = AsyncMock(return_value=post_resp)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=None)
    return patch("httpx.AsyncClient", return_value=cm), client


def _image_response(image_bytes: bytes):
    """A successful Cloud Code generateContent envelope carrying inlineData."""
    return _mock_response(status_code=200, json_data={
        "response": {"candidates": [{"content": {"parts": [
            {"text": "Here is your image."},
            {"inlineData": {
                "mimeType": "image/png",
                "data": base64.b64encode(image_bytes).decode("ascii"),
            }},
        ]}}]},
    })


# ---------------------------------------------------------------------------
# generate_antigravity_image — request shape + response decoding
# ---------------------------------------------------------------------------

async def test_generate_antigravity_image_posts_to_generate_content_with_image_modality():
    resp = _image_response(GENERATED_IMAGE_BYTES)
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await ag.generate_antigravity_image(
            AG_CHAT_URL, "tok-ag-shape", "gemini-3.1-flash-image", "a red cube")

    # Decoded bytes come straight from inlineData.data.
    assert result == GENERATED_IMAGE_BYTES

    url, kwargs = client.post.await_args.args[0], client.post.await_args.kwargs
    assert url == AG_GEN_ENDPOINT
    payload = kwargs["json"]
    assert payload["model"] == "gemini-3.1-flash-image"
    assert payload["userAgent"] == "antigravity"
    assert payload["requestType"] == "agent"
    assert payload["requestId"].startswith("agent-")
    gen_config = payload["request"]["generationConfig"]
    assert gen_config["responseModalities"] == ["TEXT", "IMAGE"]
    contents = payload["request"]["contents"]
    assert len(contents) == 1
    assert contents[0]["role"] == "user"
    assert contents[0]["parts"] == [{"text": "a red cube"}]
    assert kwargs["headers"]["Authorization"] == "Bearer tok-ag-shape"


async def test_generate_antigravity_image_includes_input_image_part_before_prompt():
    source_bytes = _png_bytes(1, 1)
    resp = _image_response(EDITED_IMAGE_BYTES)
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher:
        result = await ag.generate_antigravity_image(
            AG_CHAT_URL, "tok-ag-edit", "gemini-3.1-flash-image", "make it blue",
            input_image_bytes=source_bytes, input_mime="image/png")

    assert result == EDITED_IMAGE_BYTES
    parts = client.post.await_args.kwargs["json"]["request"]["contents"][0]["parts"]
    assert len(parts) == 2
    # The inlineData part must precede the text prompt part.
    assert parts[0] == {
        "inlineData": {
            "mimeType": "image/png",
            "data": base64.b64encode(source_bytes).decode("ascii"),
        }
    }
    assert parts[1] == {"text": "make it blue"}


@pytest.mark.parametrize("status_code,json_data,text,expected_detail", [
    # Structured Cloud Code error envelope: the error message is surfaced.
    (403, {"error": {"message": "insufficient quota"}},
     '{"error": {"message": "insufficient quota"}}', "insufficient quota"),
    # Non-JSON error body: the raw text is surfaced instead.
    (500, None, "upstream exploded", "upstream exploded"),
])
async def test_generate_antigravity_image_raises_value_error_on_non_200(
        status_code, json_data, text, expected_detail):
    resp = _mock_response(status_code=status_code, json_data=json_data, text=text)
    patcher, client = _patch_async_client(post_resp=resp)
    with patcher, pytest.raises(
            ValueError,
            match=rf"Antigravity image error \({status_code}\): {expected_detail}"):
        await ag.generate_antigravity_image(
            AG_CHAT_URL, "tok-ag-err", "gemini-3.1-flash-image", "p")
    client.post.assert_awaited_once()


# ---------------------------------------------------------------------------
# do_generate_image — Antigravity routing (+ unconfigured-model fallback)
# ---------------------------------------------------------------------------

async def test_do_generate_image_routes_to_antigravity_when_model_resolves_to_antigravity_url(
        monkeypatch):
    """``gpt-image-1`` is not configured on any endpoint; the configured
    ``image_model`` (``gemini-3.1-flash-image``) resolves to an Antigravity
    URL, so do_generate_image must fall back to it and route the request
    through generate_antigravity_image instead of an OpenAI images endpoint.
    """
    captured = {}

    async def fake_ag_image(url, token, model_id, prompt, **kwargs):
        captured["args"] = (url, token, model_id, prompt)
        captured["kwargs"] = kwargs
        return GENERATED_IMAGE_BYTES

    monkeypatch.setattr(ag, "generate_antigravity_image", fake_ag_image)

    def fake_resolve(spec, owner=None, model_type=None):
        if spec == "gemini-3.1-flash-image":
            return (AG_CHAT_URL, "gemini-3.1-flash-image",
                    {"Authorization": "Bearer tok-ag-route"})
        raise ValueError(f"No endpoint found with image model '{spec}'.")

    monkeypatch.setattr(ai_interaction, "_resolve_model", fake_resolve)
    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True})
    monkeypatch.setattr(
        settings, "get_user_setting",
        lambda key, owner="", default=None: (
            "gemini-3.1-flash-image" if key == "image_model" else default))

    result = await ai_interaction.do_generate_image(
        json.dumps({"prompt": "a red cube", "model": "gpt-image-1"}),
        incognito=True,
    )

    assert "error" not in result
    # Routed to Antigravity with the *configured* model, not gpt-image-1.
    assert captured["args"] == (
        AG_CHAT_URL, "tok-ag-route", "gemini-3.1-flash-image", "a red cube")
    assert captured["kwargs"] == {}
    assert result["image_model"] == "gemini-3.1-flash-image"
    assert result["image_prompt"] == "a red cube"
    assert result["image_url"].startswith("data:image/png;base64,")
    assert base64.b64decode(result["image_url"].split(",", 1)[1]) == GENERATED_IMAGE_BYTES
    # Incognito: no gallery record, no disk artifact.
    assert result["image_id"] is None


# ---------------------------------------------------------------------------
# do_edit_image — Antigravity routing with the uploaded image bytes
# ---------------------------------------------------------------------------

async def test_do_edit_image_routes_to_antigravity_with_uploaded_image_bytes(
        tmp_path, monkeypatch):
    source_png = _png_bytes(1, 1)
    img_file = tmp_path / "source.png"
    img_file.write_bytes(source_png)

    captured = {}

    async def fake_ag_image(url, token, model_id, prompt, *,
                            input_image_bytes=None, input_mime="image/png", **kwargs):
        captured["args"] = (url, token, model_id, prompt)
        captured["input_image_bytes"] = input_image_bytes
        captured["input_mime"] = input_mime
        # The edited output must be a valid image for the save path.
        return _png_bytes(2, 2)

    monkeypatch.setattr(ag, "generate_antigravity_image", fake_ag_image)

    def fake_resolve(spec, owner=None, model_type=None):
        if spec == "gemini-3.1-flash-image":
            return (AG_CHAT_URL, "gemini-3.1-flash-image",
                    {"Authorization": "Bearer tok-ag-edit"})
        raise ValueError(f"No endpoint found with image model '{spec}'.")

    monkeypatch.setattr(ai_interaction, "_resolve_model", fake_resolve)
    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True})
    monkeypatch.setattr(
        settings, "get_user_setting", lambda key, owner="", default=None: default)

    result = await ai_interaction.do_edit_image(
        "make it blue", str(img_file),
        model_spec="gemini-3.1-flash-image", incognito=True,
    )

    assert "error" not in result
    # The uploaded file's exact bytes are forwarded to generate_antigravity_image.
    assert captured["args"] == (
        AG_CHAT_URL, "tok-ag-edit", "gemini-3.1-flash-image", "make it blue")
    assert captured["input_image_bytes"] == source_png
    assert captured["input_mime"] == "image/png"
    assert result["image_model"] == "gemini-3.1-flash-image"
    assert result["image_prompt"] == "make it blue"
    assert result["image_size"] == "2x2"
    assert result["image_url"].startswith("data:image/png;base64,")
    assert base64.b64decode(result["image_url"].split(",", 1)[1]) == _png_bytes(2, 2)
    # Incognito: no gallery record.
    assert result["image_id"] is None