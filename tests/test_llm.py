"""Запросы к модели: правка сообщения и выжимка. OpenRouter подменён."""

from types import SimpleNamespace

import pytest

from services import llm


def fake_client(monkeypatch, answer=None, error: Exception | None = None) -> list[dict]:
    calls: list[dict] = []

    async def create(**kwargs):
        calls.append(kwargs)
        if error:
            raise error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_client", lambda: client)
    return calls


async def test_fix_text_returns_corrected_text(monkeypatch):
    calls = fake_client(monkeypatch, " Привет, как дела? ")
    assert await llm.fix_text("превет как дела?") == "Привет, как дела?"

    request = calls[0]
    assert request["model"] == llm.CLEANER_MODEL and request["timeout"] == llm.REQUEST_TIMEOUT
    assert "мат" in request["messages"][0]["content"]
    assert "<<<СООБЩЕНИЕ>>>\nпревет как дела?\n<<<КОНЕЦ>>>" in request["messages"][1]["content"]


@pytest.mark.parametrize("answer", [
    "", None, "   ",
    "Конечно! Вот исправленный вариант вашего сообщения, я поправил орфографию и пунктуацию.",
])
async def test_fix_text_rejects_non_edits(monkeypatch, answer):
    fake_client(monkeypatch, answer)
    with pytest.raises(llm.LLMError):
        await llm.fix_text("превет")


async def test_fix_text_strips_echoed_markers(monkeypatch):
    fake_client(monkeypatch, "<<<СООБЩЕНИЕ>>>\nПривет\n<<<КОНЕЦ>>>")
    assert await llm.fix_text("превет") == "Привет"


async def test_service_error_becomes_llm_error(monkeypatch):
    fake_client(monkeypatch, error=RuntimeError("401 sk-or-secret"))
    with pytest.raises(llm.LLMError) as e:
        await llm.summarize("[10.11.2026 10:00] я: привет", "Анна")
    assert "sk-or-secret" not in str(e.value)  # в чат уходит только тип ошибки


async def test_summarize_passes_dialog_as_data(monkeypatch):
    calls = fake_client(monkeypatch, "— созвон в пятницу")
    assert await llm.summarize("[10.11.2026 10:00] Анна: созвонимся в пятницу", "Анна") == "— созвон в пятницу"
    assert "«Анна»" in calls[0]["messages"][1]["content"]
    assert "данные" in calls[0]["messages"][0]["content"]
