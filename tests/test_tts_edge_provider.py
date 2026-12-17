"""Offline unit tests for the Edge TTS provider path in TTSService.

edge_tts.Communicate is mocked via a fake module registered in sys.modules,
so these tests never touch the network. Coverage:
  - available: True for provider="edge" when edge_tts is importable,
    False when tts_enabled is False (and False when edge_tts is missing).
  - _edge_rate: speed -> signed percent offset ("+0%", "+25%", "-25%").
  - synthesize: dispatches to _synthesize_edge for provider="edge",
    falls back to "en-US-AriaNeural" for non-Neural voices, keeps valid
    Neural voices, and caches the resulting MP3 bytes.
  - get_stats: model reports "Edge TTS (Free Online)" for provider="edge".
"""
import sys
import types

import pytest

import services.tts.tts_service as tts_module
from services.tts.tts_service import TTSService


FAKE_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"fake-edge-audio-bytes"


def _edge_settings(**overrides):
    """Minimal settings dict matching TTSService._load_settings' shape."""
    settings = {
        "tts_enabled": True,
        "tts_provider": "edge",
        "tts_model": "tts-1",
        "tts_voice": "alloy",
        "tts_speed": "1.0",
    }
    settings.update(overrides)
    return settings


class FakeCommunicate:
    """Stand-in for edge_tts.Communicate.

    Records constructor arguments (text, voice, rate) and streams canned
    messages: one 'audio' chunk plus one non-audio message that must be
    filtered out by _synthesize_edge. No network access happens.
    """

    instances = []

    def __init__(self, text, voice=None, rate=None):
        self.text = text
        self.voice = voice
        self.rate = rate
        FakeCommunicate.instances.append(self)

    async def stream(self):
        yield {"type": "audio", "data": FAKE_MP3}
        yield {"type": "SentenceEnd", "data": None}


@pytest.fixture
def fake_edge_tts(monkeypatch):
    """Register a fake edge_tts module for the duration of one test.

    _synthesize_edge does `import edge_tts` inside the function, so a
    sys.modules entry is enough to intercept it. monkeypatch.setitem
    restores (or removes) the previous entry at teardown.
    """
    FakeCommunicate.instances = []
    module = types.ModuleType("edge_tts")
    module.Communicate = FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", module)
    return module


def _patch_find_spec(monkeypatch, findable):
    """Control importlib.util.find_spec as seen by tts_service only.

    available() probes importlib.util.find_spec("edge_tts"); swapping the
    module-level `importlib` binding keeps the patch local to tts_service
    (no global importlib mutation) and makes importability deterministic.
    """
    fake = types.SimpleNamespace(
        util=types.SimpleNamespace(
            find_spec=lambda name: object() if (findable and name == "edge_tts") else None
        )
    )
    monkeypatch.setattr(tts_module, "importlib", fake)


# ── available ──

def test_available_true_for_edge_when_edge_tts_importable(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _edge_settings())
    _patch_find_spec(monkeypatch, findable=True)
    assert service.available is True


def test_available_false_for_edge_when_edge_tts_missing(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _edge_settings())
    _patch_find_spec(monkeypatch, findable=False)
    assert service.available is False


def test_available_false_when_tts_disabled(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(
        service, "_load_settings", lambda: _edge_settings(tts_enabled=False)
    )
    # Short-circuits before any provider/import probe.
    assert service.available is False


# ── _edge_rate ──

def test_edge_rate_formats_signed_percent_offsets():
    assert TTSService._edge_rate(1.0) == "+0%"
    assert TTSService._edge_rate(1.25) == "+25%"
    assert TTSService._edge_rate(0.75) == "-25%"


# ── synthesize dispatch ──

def test_synthesize_dispatches_to_synthesize_edge(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(
        service,
        "_load_settings",
        lambda: _edge_settings(tts_voice="tr-TR-EmelNeural", tts_speed="1.25"),
    )
    calls = []

    def spy(text, voice, speed=1.0):
        calls.append((text, voice, speed))
        return FAKE_MP3

    monkeypatch.setattr(service, "_synthesize_edge", spy)
    result = service.synthesize("hello")

    assert result == FAKE_MP3
    assert calls == [("hello", "tr-TR-EmelNeural", 1.25)]


# ── _synthesize_edge via synthesize (voice fallback + caching) ──

def test_synthesize_edge_falls_back_to_aria_and_caches_mp3(monkeypatch, tmp_path, fake_edge_tts):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(
        service, "_load_settings", lambda: _edge_settings(tts_voice="alloy", tts_speed="1.0")
    )

    result = service.synthesize("hello")
    assert result == FAKE_MP3

    # 'alloy' contains no 'Neural' -> en-US-AriaNeural fallback, rate +0%.
    assert len(FakeCommunicate.instances) == 1
    comm = FakeCommunicate.instances[0]
    assert comm.text == "hello"
    assert comm.voice == "en-US-AriaNeural"
    assert comm.rate == "+0%"

    # The MP3 bytes are cached under the .mp3 extension (ID3 header).
    cached = list(tmp_path.glob("*.mp3"))
    assert len(cached) == 1
    assert cached[0].read_bytes() == FAKE_MP3

    # Second call is served from cache: no new Communicate instantiation.
    again = service.synthesize("hello")
    assert again == FAKE_MP3
    assert len(FakeCommunicate.instances) == 1


def test_synthesize_edge_keeps_valid_neural_voice(monkeypatch, tmp_path, fake_edge_tts):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(
        service,
        "_load_settings",
        lambda: _edge_settings(tts_voice="tr-TR-EmelNeural", tts_speed="1.25"),
    )

    result = service.synthesize("merhaba")
    assert result == FAKE_MP3

    assert len(FakeCommunicate.instances) == 1
    comm = FakeCommunicate.instances[0]
    # Valid Neural voice passes through untouched; speed 1.25 -> "+25%".
    assert comm.voice == "tr-TR-EmelNeural"
    assert comm.rate == "+25%"


# ── get_stats ──

def test_get_stats_reports_edge_model(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _edge_settings())
    _patch_find_spec(monkeypatch, findable=True)

    stats = service.get_stats()
    assert stats["model"] == "Edge TTS (Free Online)"
    assert stats["provider"] == "edge"
    assert stats["available"] is True