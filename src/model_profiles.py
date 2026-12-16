"""Stable runtime profiles for models with Odysseus-specific contracts."""

from pathlib import PurePosixPath
import re
from typing import Any, Dict, Optional, Tuple


AJAX_C375_MODEL_ID = "ajax_c375"
TRIAL55_BASE_MODEL_ID = "odysseus-qwen3.5-heretic-trial55-base"
GENERIC_TOOL_SCHEMA_PROFILE = "generic"
ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE = "odysseus_compact"
_ODYSSEUS_TOOL_PROFILE_TOKEN = re.compile(
    r"(?:^|[^a-z0-9])(?:odysseus|ajax)(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)


def model_id_leaf(value: object) -> str:
    """Normalize a model id while preserving provider/path aliases."""

    normalized = str(value or "").strip().lower().rstrip("/")
    return PurePosixPath(normalized).name


def is_odysseus_tool_profile_model(value: object) -> bool:
    """Return whether a model name opts into the Odysseus tool runtime."""

    return bool(_ODYSSEUS_TOOL_PROFILE_TOKEN.search(model_id_leaf(value)))


def tool_schema_profile(value: object) -> str:
    """Select the sole schema contract for a model before turn routing."""

    if is_odysseus_tool_profile_model(value):
        return ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE
    return GENERIC_TOOL_SCHEMA_PROFILE


def is_odysseus_merged_tools_model(value: object) -> bool:
    """Compatibility alias for the Odysseus tool runtime profile."""

    return is_odysseus_tool_profile_model(value)


def uses_odysseus_progressive_thinking(value: object) -> bool:
    """Models whose native Qwen thinking is selected from the turn surface."""

    return is_odysseus_tool_profile_model(value)


def supports_user_thinking_toggle(value: object) -> bool:
    """Whether the chat UI may expose an explicit thinking on/off switch."""
    leaf = model_id_leaf(value)
    if not leaf or uses_odysseus_progressive_thinking(leaf):
        return False
    if leaf.startswith(("gpt", "o1", "o3", "o4")):
        return False
    return any(pattern in leaf for pattern in (
        "kimi-k2.5", "kimi-k2.6", "kimi-k3",
        "qwen3", "qwq", "deepseek-r1", "deepseek-reasoner",
        "minimax", "m2-reap", "gemma", "stepfun", "step-3", "step3",
        "magistral", "mistral-small", "mistral-medium",
    ))


def get_model_reasoning_metadata(model: object) -> Optional[Dict[str, Any]]:
    """Return reasoning-effort metadata from ChatGPT or Antigravity catalogs."""
    slug = str(model or "").strip()
    if not slug:
        return None
    from src.chatgpt_subscription import get_chatgpt_model_metadata
    meta = get_chatgpt_model_metadata(slug)
    if meta:
        return meta
    from src.antigravity_subscription import get_antigravity_model_metadata
    return get_antigravity_model_metadata(slug)


def validate_reasoning_effort_for_model(model: object, effort: object) -> Optional[str]:
    """Validate an effort string against any supported subscription catalog."""
    if not effort:
        return None
    effort_clean = str(effort).strip().lower()
    if effort_clean in {"", "default"}:
        return None
    meta = get_model_reasoning_metadata(model)
    if not meta:
        return None
    supported = [str(lvl).strip().lower() for lvl in meta.get("supported_reasoning_levels", [])]
    return effort_clean if effort_clean in supported else None


def resolve_session_thinking_mode(
    sess: Any,
    *,
    explicit_thinking_mode: Optional[str] = None,
    explicit_reasoning_effort: Any = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve effective (thinking_mode, reasoning_effort) for a chat turn.

    Sessions without an on/off toggle store ``thinking_mode == "off"`` as their
    Default state. For Antigravity subscription routes, treat that session
    default as unset (``None``) rather than disabling upstream thinking.
    """
    model = getattr(sess, "model", "") or ""
    endpoint_url = getattr(sess, "endpoint_url", "") or ""
    session_mode = str(getattr(sess, "thinking_mode", "") or "off").lower()

    from src.antigravity_subscription import is_antigravity_subscription_base
    is_antigravity = is_antigravity_subscription_base(endpoint_url)

    thinking_mode = explicit_thinking_mode
    if thinking_mode is None and session_mode in {"on", "off"}:
        thinking_mode = None if (is_antigravity and session_mode == "off") else session_mode
    if not supports_user_thinking_toggle(model) and not is_antigravity:
        thinking_mode = "off"

    raw_effort = explicit_reasoning_effort
    if not raw_effort and session_mode.startswith("effort:"):
        raw_effort = session_mode[7:].strip()
    reasoning_effort = validate_reasoning_effort_for_model(model, raw_effort)
    return thinking_mode, reasoning_effort
