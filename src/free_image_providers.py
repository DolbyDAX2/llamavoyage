"""
free_image_providers.py

Key-free ("free") image generation providers used by the built-in image model
picker. ``src/ai_interaction.py::do_generate_image`` imports
``generate_free_image_bytes`` / ``is_free_image_model`` from here, and
``static/js/settings/imageModels.js`` lists ``FREE_IMAGE_MODEL_CHOICES`` as
built-in options so users can generate images without configuring an API key.

Providers
---------
- ``pollinations:*``  — https://image.pollinations.ai (no key, no account).
- ``cloudflare:*``    — Cloudflare Workers AI (free tier; needs account id +
  API token, supplied via settings ``cf_account_id`` / ``cf_api_token`` or
  the ``CF_ACCOUNT_ID`` / ``CF_API_TOKEN`` environment variables).
"""

import base64
import logging
import os
from typing import Optional, Tuple
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

# (model_spec, human label) — keep in sync with static/js/settings/imageModels.js.
FREE_IMAGE_MODEL_CHOICES: Tuple[Tuple[str, str], ...] = (
    ("pollinations:flux", "Pollinations (Free, no key) — flux"),
    ("pollinations:turbo", "Pollinations (Free, no key) — turbo"),
    ("cloudflare:@cf/black-forest-labs/flux-1-schnell", "Cloudflare Workers AI — FLUX.1 Schnell"),
    ("cloudflare:@cf/stabilityai/stable-diffusion-xl-base-1.0", "Cloudflare Workers AI — SDXL Base"),
)

_POLLINATIONS_BASE_URL = "https://image.pollinations.ai/prompt/"
_CLOUDFLARE_BASE_URL = "https://api.cloudflare.com/client/v4/accounts"

_POLLINATIONS_DEFAULT_MODEL = "flux"
_CLOUDFLARE_DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"

# Dimension clamps: keep absurd requests away from the providers while still
# accepting anything sane the UI can express.
_MIN_DIM = 64
_MAX_DIM = 4096


def is_free_image_model(model_spec: Optional[str]) -> bool:
    """True when ``model_spec`` selects a key-free provider.

    Accepts the bare provider names (``pollinations``, ``cloudflare``) and the
    ``provider:model`` form. Matching is case-insensitive and ignores
    surrounding whitespace.
    """
    if not model_spec:
        return False
    normalized = str(model_spec).strip().lower()
    return (
        normalized == "pollinations"
        or normalized == "cloudflare"
        or normalized.startswith("pollinations:")
        or normalized.startswith("cloudflare:")
    )


def _parse_size(size: Optional[str]) -> Tuple[int, int]:
    """Parse ``"WxH"`` into clamped (width, height); anything invalid -> 1024x1024."""
    width, height = 1024, 1024
    try:
        if size:
            parts = str(size).strip().lower().split("x")
            if len(parts) == 2:
                width = int(float(parts[0].strip()))
                height = int(float(parts[1].strip()))
    except (TypeError, ValueError):
        width, height = 1024, 1024
    width = max(_MIN_DIM, min(_MAX_DIM, width))
    height = max(_MIN_DIM, min(_MAX_DIM, height))
    return width, height


def _split_spec(model_spec: str) -> Tuple[str, str]:
    """Split ``provider[:model]`` into (provider, model), both stripped."""
    spec = str(model_spec or "").strip()
    if ":" in spec:
        provider, _, model = spec.partition(":")
        return provider.strip().lower(), model.strip()
    return spec.lower(), ""


def _cloudflare_credentials(settings: Optional[dict]) -> Tuple[str, str]:
    """Resolve (account_id, api_token) from settings first, then environment."""
    settings = settings or {}
    account_id = str(
        settings.get("cf_account_id") or os.getenv("CF_ACCOUNT_ID") or ""
    ).strip()
    api_token = str(
        settings.get("cf_api_token") or os.getenv("CF_API_TOKEN") or ""
    ).strip()
    if not account_id:
        raise ValueError(
            "Cloudflare account ID is required for free Cloudflare image models "
            "(set cf_account_id in image settings or CF_ACCOUNT_ID)."
        )
    if not api_token:
        raise ValueError(
            "Cloudflare API token is required for free Cloudflare image models "
            "(set cf_api_token in image settings or CF_API_TOKEN)."
        )
    return account_id, api_token


async def _generate_pollinations_bytes(
    prompt: str, model: str, width: int, height: int
) -> bytes:
    url = (
        f"{_POLLINATIONS_BASE_URL}{quote(prompt, safe='')}"
        f"?model={model}&width={width}&height={height}&nologo=true"
    )
    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
        resp = await client.get(url)
    if resp.status_code != 200:
        raise ValueError(
            f"Pollinations image request failed (HTTP {resp.status_code})"
        )
    content = resp.content or b""
    content_type = (resp.headers.get("content-type") or "").lower()
    if not content or "html" in content_type or content.lstrip()[:1] == b"<":
        raise ValueError(
            "Pollinations returned an empty or non-image response "
            "(the service may be rate-limited or overloaded)"
        )
    return content


async def _generate_cloudflare_bytes(
    prompt: str, model: str, settings: Optional[dict]
) -> bytes:
    account_id, api_token = _cloudflare_credentials(settings)
    url = f"{_CLOUDFLARE_BASE_URL}/{account_id}/ai/run/{model}"
    # FLUX.1 Schnell is step-tuned and accepts num_steps; SDXL and other
    # Workers AI image models reject extra parameters, so send prompt only.
    payload = {"prompt": prompt}
    if "schnell" in model.lower():
        payload["num_steps"] = 4
    headers = {"Authorization": f"Bearer {api_token}"}
    async with httpx.AsyncClient(timeout=90) as client:
        resp = await client.post(url, json=payload, headers=headers)
    if resp.status_code >= 400:
        raise ValueError(
            f"Cloudflare Workers AI request failed (HTTP {resp.status_code})"
        )
    content_type = (resp.headers.get("content-type") or "").lower()
    if content_type.startswith("image/"):
        return resp.content
    try:
        data = resp.json()
    except ValueError:
        raise ValueError(
            "Cloudflare Workers AI returned a non-image, non-JSON response"
        )
    result = data.get("result") if isinstance(data, dict) else None
    image_b64 = result.get("image") if isinstance(result, dict) else None
    if not image_b64:
        raise ValueError(
            "Cloudflare Workers AI response did not include an image"
        )
    try:
        return base64.b64decode(image_b64)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Cloudflare Workers AI returned invalid base64 image data: {exc}"
        )


async def generate_free_image_bytes(
    model_spec: str,
    prompt: str,
    *,
    size: str = "1024x1024",
    settings: Optional[dict] = None,
) -> Tuple[bytes, str]:
    """Generate an image with a key-free provider.

    Returns ``(image_bytes, resolved_model_spec)`` where the resolved spec is
    ``pollinations:<model>`` or ``cloudflare:<model>``. Raises ``ValueError``
    on any provider/credential/response problem.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("Image prompt is required")
    provider, model = _split_spec(model_spec)
    if provider not in ("pollinations", "cloudflare"):
        raise ValueError(f"Unsupported free image provider in '{model_spec}'")
    if provider == "cloudflare":
        model = model or _CLOUDFLARE_DEFAULT_MODEL
        content = await _generate_cloudflare_bytes(prompt, model, settings)
        return content, f"cloudflare:{model}"
    model = model or _POLLINATIONS_DEFAULT_MODEL
    width, height = _parse_size(size)
    content = await _generate_pollinations_bytes(prompt, model, width, height)
    return content, f"pollinations:{model}"