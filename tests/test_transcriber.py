"""Выбор движка и запасной путь. GigaAM и Deepgram замоканы: ни модель, ни сеть не нужны."""
import asyncio
import sys

import pytest

from services import transcriber


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("ASR_ENGINE", "DEEPGRAM_API_KEY", "ASR_THREADS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transcriber, "RETRY_DELAY", 0)


class Calls:
    """Подменяет оба движка и считает обращения к ним."""

    def __init__(self, monkeypatch, gigaam=None, deepgram=None):
        self.gigaam = 0
        self.deepgram = 0
        gigaam_results = list(gigaam or [])
        deepgram_results = list(deepgram or [])

        def fake_gigaam(audio_bytes):
            self.gigaam += 1
            result = gigaam_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        async def fake_deepgram(audio_bytes):
            self.deepgram += 1
            result = deepgram_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(transcriber, "_gigaam_sync", fake_gigaam)
        monkeypatch.setattr(transcriber, "_transcribe_once", fake_deepgram)


def run(coro):
    return asyncio.run(coro)


def test_default_engine_is_gigaam(monkeypatch):
    calls = Calls(monkeypatch, gigaam=["Привет, мир."])
    assert run(transcriber.transcribe(b"audio")) == "Привет, мир."
    assert (calls.gigaam, calls.deepgram) == (1, 0)


def test_unknown_engine_falls_back_to_gigaam(monkeypatch):
    monkeypatch.setenv("ASR_ENGINE", "whisper")
    calls = Calls(monkeypatch, gigaam=["текст"])
    assert run(transcriber.transcribe(b"audio")) == "текст"
    assert (calls.gigaam, calls.deepgram) == (1, 0)


def test_deepgram_engine_skips_gigaam(monkeypatch):
    monkeypatch.setenv("ASR_ENGINE", "Deepgram")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    calls = Calls(monkeypatch, deepgram=["из облака"])
    assert run(transcriber.transcribe(b"audio")) == "из облака"
    assert (calls.gigaam, calls.deepgram) == (0, 1)


def test_gigaam_failure_falls_back_to_deepgram(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    calls = Calls(monkeypatch, gigaam=[RuntimeError("boom")], deepgram=["запасной текст"])
    assert run(transcriber.transcribe(b"audio")) == "запасной текст"
    assert (calls.gigaam, calls.deepgram) == (1, 1)


def test_fallback_keeps_deepgram_retries(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    calls = Calls(
        monkeypatch,
        gigaam=[RuntimeError("boom")],
        deepgram=[ConnectionError("сеть"), "", "с третьей попытки"],
    )
    assert run(transcriber.transcribe(b"audio")) == "с третьей попытки"
    assert (calls.gigaam, calls.deepgram) == (1, 3)


def test_gigaam_failure_without_key_raises(monkeypatch):
    calls = Calls(monkeypatch, gigaam=[RuntimeError("boom")])
    with pytest.raises(RuntimeError, match="boom"):
        run(transcriber.transcribe(b"audio"))
    assert (calls.gigaam, calls.deepgram) == (1, 0)


def test_gigaam_and_deepgram_both_fail_raises_deepgram_error(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    calls = Calls(monkeypatch, gigaam=[RuntimeError("boom")], deepgram=[ConnectionError("сеть")] * 3)
    with pytest.raises(ConnectionError):
        run(transcriber.transcribe(b"audio"))
    assert (calls.gigaam, calls.deepgram) == (1, 3)


def test_empty_gigaam_result_is_not_sent_to_cloud(monkeypatch):
    """Тишина — не ошибка: запись не должна уходить в Deepgram."""
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    calls = Calls(monkeypatch, gigaam=[""])
    assert run(transcriber.transcribe(b"audio")) == ""
    assert (calls.gigaam, calls.deepgram) == (1, 0)


def test_one_voice_at_a_time(monkeypatch):
    """Параллельные голосовые распознаются строго по очереди."""
    import threading
    import time

    active = 0
    peak = 0
    lock = threading.Lock()

    def slow_gigaam(audio_bytes):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return "ok"

    monkeypatch.setattr(transcriber, "_gigaam_sync", slow_gigaam)
    monkeypatch.setattr(transcriber, "_semaphore", asyncio.Semaphore(1))

    async def many():
        return await asyncio.gather(*(transcriber.transcribe(b"a") for _ in range(4)))

    assert run(many()) == ["ok"] * 4
    assert peak == 1


def test_warmup_with_deepgram_does_not_load_gigaam(monkeypatch):
    monkeypatch.setenv("ASR_ENGINE", "deepgram")
    monkeypatch.setattr(transcriber, "_warmup_sync", lambda: pytest.fail("GigaAM не должен грузиться"))
    run(transcriber.warmup())
    assert "torch" not in sys.modules and "gigaam" not in sys.modules


def test_warmup_failure_does_not_stop_bot(monkeypatch):
    def broken():
        raise FileNotFoundError("нет весов")

    monkeypatch.setattr(transcriber, "_warmup_sync", broken)
    monkeypatch.setattr(transcriber, "_semaphore", asyncio.Semaphore(1))
    run(transcriber.warmup())  # не бросает


def test_recognize_joins_chunk_texts(monkeypatch):
    """Склейка: текст кусков соединяется пробелом, пустые куски пропускаются."""
    np = pytest.importorskip("numpy")
    torch = pytest.importorskip("torch")
    from services.audio import SAMPLE_RATE

    texts = iter(["Первая часть.", "  ", "Вторая часть."])

    class FakeModel:
        def forward(self, wav, length):
            assert wav.shape[-1] <= 24 * SAMPLE_RATE
            return wav, length

        def _decode(self, encoded, encoded_len, length):
            return [(next(texts), None)]

    monkeypatch.setattr(transcriber, "_load_model", lambda: FakeModel())
    rng = np.random.default_rng(0)
    samples = (rng.standard_normal(60 * SAMPLE_RATE) * 0.1).astype(np.float32)
    assert transcriber._recognize(samples) == "Первая часть. Вторая часть."
    assert torch is not None
