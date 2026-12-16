"""LlamaVoyage version identity and document-modal drag hygiene.

The fork advertises its own release version on top of the upstream Odysseus
identity, and two pieces of chrome must keep working while that happens:

* ``/api/version`` and the settings-sidebar footer name the build. When the
  payload carries ``voyage_version`` the footer leads with the fork
  ("LlamaVoyage v…") and keeps the upstream core version as the hover title;
  when it does not (an older backend), the footer must fall back to the
  untouched upstream format. Both directions are exercised against the
  shipped module in node rather than asserted on as text.
* The document-library modal is one big draggable surface, but its header
  buttons (``#doclib-close`` and the minimize control) live inside it. Unless
  ``makeWindowDraggable``'s ``skipSelector`` exempts those classes, a click
  meant to close or minimize also starts a drag. The theme carries the same
  hazard in mirror image: the bare ``.modal`` wrapper must never pick up the
  glass/backdrop-filter or shadow rules — those belong to ``.modal-content``
  and friends, or the frosted surface lands on the transparent wrapper.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]

requires_node = pytest.mark.skipif(
    not shutil.which("node"), reason="node binary not on PATH"
)


def _format_build_info(payload):
    """Run the shipped sidebar formatter over one payload and return its result."""
    source = (
        "import { formatSettingsBuildInfo } from "
        "'./static/js/settings/sidebar.js';\n"
        f"console.log(JSON.stringify(formatSettingsBuildInfo({json.dumps(payload)})));\n"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


# ---------------------------------------------------------------------------
# 1. Version identity: the constant and the /api/version handler
# ---------------------------------------------------------------------------


def test_voyage_version_constant_is_pinned():
    from core.constants import VOYAGE_VERSION

    assert VOYAGE_VERSION == "1.2.0"


async def test_version_handler_reports_voyage_version_alongside_upstream_fields():
    from app import get_version

    payload = await get_version()

    assert payload["voyage_version"] == "1.2.0"
    # The upstream trio the sidebar footer already renders must survive.
    assert set(payload) >= {"version", "build", "source_commit"}
    assert all(isinstance(payload[k], str) and payload[k] for k in payload)


# ---------------------------------------------------------------------------
# 2. Sidebar footer format with and without voyage_version
# ---------------------------------------------------------------------------


@requires_node
def test_voyage_payload_leads_with_fork_version_and_keeps_core_title():
    info = _format_build_info(
        {
            "voyage_version": "1.2.0",
            "version": "1.0.4-dev.s1",
            "build": "0.20.19",
            "source_commit": "2a56051cb509b25809cbca49e4cc04487ffecfde",
        }
    )

    assert info["versionLabel"] == "LlamaVoyage v1.2.0"
    assert info["versionTitle"] == "Odysseus core v1.0.4-dev.s1 · build 0.20.19"


@requires_node
def test_payload_without_voyage_version_keeps_upstream_format():
    """An older backend answers without ``voyage_version``; the footer must
    not invent a fork label or a core title in that case."""
    info = _format_build_info(
        {
            "version": "1.0.3",
            "build": "0.20.19",
            "source_commit": "abcdef1234567890abcdef1234567890abcdef12",
        }
    )

    assert info["versionLabel"] == "v1.0.3 · build 0.20.19"
    assert info["versionTitle"] == ""


# ---------------------------------------------------------------------------
# 3. Document-library modal: drag must not swallow the chrome buttons
# ---------------------------------------------------------------------------


def test_doclib_drag_skips_close_and_minimize_buttons():
    source = (
        ROOT / "static" / "js" / "documentLibrary.js"
    ).read_text(encoding="utf-8")

    # The markup the exemption has to protect: the close button carries the
    # class the skip list keys on, and the click handler is wired to its id.
    assert re.search(
        r'class="close-btn"[^>]*\bid="doclib-close"'
        r'|\bid="doclib-close"[^>]*class="close-btn"',
        source,
    ), "doclib close-button markup not found"
    assert "getElementById('doclib-close')" in source

    match = re.search(r"makeWindowDraggable\([\s\S]*?skipSelector:\s*'([^']*)'", source)
    assert match, "makeWindowDraggable(...) with a skipSelector was not found"
    selectors = {s.strip() for s in match.group(1).split(",")}
    assert ".close-btn" in selectors, selectors
    assert ".modal-minimize-btn" in selectors, selectors


# ---------------------------------------------------------------------------
# 4. Theme: the bare .modal wrapper must not become a glass/shadow surface
# ---------------------------------------------------------------------------


def _css_rules(css):
    """Flat (selector-list, body) pairs. custom-theme.css has no @media
    nesting, so brace matching stays honest once comments are stripped."""
    cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    return [
        (m.group(1).strip(), m.group(2))
        for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", cleaned)
    ]


def test_bare_modal_selector_is_never_a_glass_or_shadow_surface():
    css = (ROOT / "static" / "custom-theme.css").read_text(encoding="utf-8")

    offenders = []
    styled = set()
    for selectors, body in _css_rules(css):
        if "backdrop-filter" not in body and "box-shadow" not in body:
            continue
        for sel in (s.strip() for s in selectors.split(",")):
            if not sel:
                continue
            styled.add(sel)
            if sel == ".modal":
                offenders.append(selectors)

    assert not offenders, f"bare .modal styled as glass/shadow surface: {offenders}"
    # Positive half: the content wrapper IS the surface that gets the treatment.
    assert ".modal-content" in styled
