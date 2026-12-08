import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pipeline_ai_optimizer as pao  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """No real external tools or optional env flags leak into tests."""
    pao._tool_available.cache_clear()
    for var in ("REPOMIX_AVAILABLE", "RTK_AVAILABLE", "MAX_TOKENS", "EFFORT_LEVEL",
                "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(pao, "_tool_available", _no_tools)
    # Tools run by bare name, so tests see stable command lines on any machine.
    monkeypatch.setattr(pao.shutil, "which", lambda name: None)
    # No real client in tests: token counting falls back to chars/4, offline.
    monkeypatch.setattr(pao, "make_client", lambda: None)
    yield


def _no_tools(name: str) -> bool:
    return False


_no_tools.cache_clear = lambda: None  # type: ignore[attr-defined]


def make_usage(input_tokens=1200, output_tokens=300, cache_read=0, cache_write=0):
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                           cache_read_input_tokens=cache_read,
                           cache_creation_input_tokens=cache_write)


def make_message(text="", stop_reason="end_turn", model="claude-opus-5-5", category=None,
                 usage="default"):
    content = [SimpleNamespace(type="thinking", thinking=""),
               SimpleNamespace(type="text", text=text)]
    stop_details = SimpleNamespace(category=category, explanation="declined") \
        if stop_reason == "refusal" else None
    return SimpleNamespace(content=content, stop_reason=stop_reason,
                           stop_details=stop_details, model=model,
                           usage=make_usage() if usage == "default" else usage)


class _FakeStream:
    def __init__(self, message):
        self._message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._message


class _FakeMessages:
    def __init__(self, message):
        self._message = message
        self.calls: list[dict] = []

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeStream(self._message)


class FakeClient:
    def __init__(self, message):
        self.messages = _FakeMessages(message)
        self.beta = SimpleNamespace(messages=_FakeMessages(message))


@pytest.fixture
def fake_client():
    return FakeClient


@pytest.fixture
def message():
    return make_message


def write(tmp_path, name, text):
    """Write text to tmp_path/name as-is (no newline translation) and return the path."""
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="")
    return p
