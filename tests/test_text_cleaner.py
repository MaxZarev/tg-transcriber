"""Отключение правки через LLM переменной CLEANER_ENABLED."""
import asyncio

import pytest

from services import text_cleaner


def _forbid_network(monkeypatch):
    monkeypatch.setattr(text_cleaner, "_client", lambda: pytest.fail("в сеть ходить нельзя"))


@pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", " FALSE "])
def test_cleaner_disabled_returns_text_untouched(monkeypatch, value):
    monkeypatch.setenv("CLEANER_ENABLED", value)
    _forbid_network(monkeypatch)
    assert asyncio.run(text_cleaner.clean_text("Привет, как дела?")) == "Привет, как дела?"


@pytest.mark.parametrize("value", [None, "true", "1", "yes"])
def test_cleaner_enabled_calls_model(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CLEANER_ENABLED", raising=False)
    else:
        monkeypatch.setenv("CLEANER_ENABLED", value)
    seen = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            seen.update(kwargs)
            message = type("M", (), {"content": "Исправлено."})()
            return type("R", (), {"choices": [type("C", (), {"message": message})()]})()

    fake = type("Client", (), {"chat": type("Chat", (), {"completions": FakeCompletions()})()})()
    monkeypatch.setattr(text_cleaner, "_client", lambda: fake)
    from services import transcriber

    # после GigaAM текст не правится и в сеть не уходит
    monkeypatch.setattr(transcriber, "last_engine", lambda: "gigaam")
    assert asyncio.run(text_cleaner.clean_text("исправлено")) == "исправлено"
    assert not seen
    # после Deepgram — правится
    monkeypatch.setattr(transcriber, "last_engine", lambda: "deepgram")
    assert asyncio.run(text_cleaner.clean_text("исправлено")) == "Исправлено."
    assert seen["model"] == text_cleaner.CLEANER_MODEL
