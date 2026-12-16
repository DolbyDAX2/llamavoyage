"""Voyage is the default theme: pin its palette position, the legacy alias,
the saved-theme migration, and the Voyage bridge's brand/preset mapping.

The runtime checks drive the THEMES literal and the non-enumerable `dark`
alias definition through `node --input-type=module` (same approach as
test_bg_effect_clock_js.py); they skip when `node` is not installed. The
full module cannot be imported under node — its dependency graph touches
browser globals (e.g. colorPicker.js reads HTMLInputElement.prototype at
top level) — so the harness extracts those two blocks verbatim from source.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
THEME_JS = (ROOT / "static/js/theme.js").read_text(encoding="utf-8")
BRIDGE_JS = (ROOT / "static/js/voyage/themeBridge.js").read_text(encoding="utf-8")
_HAS_NODE = shutil.which("node") is not None


def _themes_block() -> str:
    match = re.search(r"export const THEMES = \{.*?\n\};", THEME_JS, re.DOTALL)
    assert match, "no THEMES literal found in theme.js"
    return match.group(0)


def _dark_alias_block() -> str:
    match = re.search(
        r"Object\.defineProperty\(THEMES, 'dark', \{.*?\n\}\);", THEME_JS, re.DOTALL
    )
    assert match, "no non-enumerable `dark` alias definition found in theme.js"
    return match.group(0)


def _get_saved_body() -> str:
    match = re.search(r"export function getSaved\(\) \{.*?\n\}", THEME_JS, re.DOTALL)
    assert match, "no getSaved() found in theme.js"
    return match.group(0)


def test_voyage_is_the_first_preset_with_its_palette() -> None:
    block = _themes_block()
    assert block.index("voyage:") < block.index("odysseus:")
    voyage = block.split("voyage:", 1)[1].split("odysseus:", 1)[0]
    assert "bg:'#0d0e15'" in voyage
    assert "red:'#7c5cf6'" in voyage


def test_odysseus_preset_keeps_its_palette() -> None:
    block = _themes_block()
    odysseus = block.split("odysseus:", 1)[1].split("},", 1)[0]
    assert "bg:'#282c34'" in odysseus
    assert "red:'#e06c75'" in odysseus


def test_dark_alias_is_defined_but_hidden_from_enumeration() -> None:
    alias = _dark_alias_block()
    assert "value: THEMES.odysseus" in alias
    assert "enumerable: false" in alias


def test_default_theme_is_voyage() -> None:
    assert re.search(r"^const DEFAULT_THEME = 'voyage';$", THEME_JS, re.MULTILINE)


def test_get_saved_migrates_legacy_dark_to_voyage() -> None:
    body = _get_saved_body()
    assert "obj.name === 'dark'" in body
    assert "obj.name = 'voyage'" in body
    assert "obj.colors = { ...THEMES.voyage }" in body


def test_theme_bridge_maps_voyage_and_light_to_brand_and_odysseus_to_preset() -> None:
    match = re.search(r"const custom = \((.*?)\) \? 'brand' : 'preset';", BRIDGE_JS)
    assert match, "no brand/preset mapping found in themeBridge.js"
    condition = match.group(1)
    for name in ("voyage", "light"):
        assert f"name === '{name}'" in condition, name
    # odysseus must fall through to the 'preset' branch.
    assert "name === 'odysseus'" not in condition


def test_theme_palette_includes_voyage_and_odysseus() -> None:
    from src.theme_palette import THEME_PRESETS

    assert "voyage" in THEME_PRESETS
    assert "odysseus" in THEME_PRESETS


_RUNTIME_TAIL = """
const keys = Object.keys(THEMES);
const darkDescriptor = Object.getOwnPropertyDescriptor(THEMES, 'dark');
console.log(JSON.stringify({
  first: keys[0],
  second: keys[1],
  darkInKeys: keys.includes('dark'),
  darkEnumerable: darkDescriptor ? darkDescriptor.enumerable : null,
  darkResolvesToOdysseus: THEMES.dark === THEMES.odysseus,
}));
"""


def _run_theme_runtime() -> dict:
    js = (
        _themes_block().replace("export const THEMES", "const THEMES")
        + "\n"
        + _dark_alias_block()
        + "\n"
        + _RUNTIME_TAIL
    )
    proc = subprocess.run(
        ["node", "--input-type=module"],
        input=js, capture_output=True, text=True, cwd=str(ROOT), timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_runtime_theme_keys_order_and_dark_alias():
    out = _run_theme_runtime()
    assert out["first"] == "voyage"
    assert out["second"] == "odysseus"
    assert out["darkInKeys"] is False
    assert out["darkEnumerable"] is False
    assert out["darkResolvesToOdysseus"] is True