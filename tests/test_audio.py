"""Декодирование через ffmpeg и нарезка на куски до 24 с."""
import shutil
import subprocess

import numpy as np
import pytest

from services.audio import HOP_SECONDS, SAMPLE_RATE, decode_audio, split_chunks

SR = SAMPLE_RATE
MAX_SAMPLES = 24 * SR
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="нужен ffmpeg")


def tone(seconds: float, amplitude: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (amplitude * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def quiet(seconds: float) -> np.ndarray:
    """Тихая пауза (не цифровой ноль, как в настоящей записи)."""
    rng = np.random.default_rng(1)
    return (rng.standard_normal(int(seconds * SR)) * 1e-4).astype(np.float32)


def test_short_audio_is_one_chunk():
    x = tone(10)
    hop = int(HOP_SECONDS * SR)
    assert split_chunks(x) == [(0, len(x) // hop * hop)]  # без хвоста короче 30 мс


def test_empty_audio_gives_no_chunks():
    assert split_chunks(np.zeros(0, dtype=np.float32)) == []


def test_exactly_max_length_is_not_cut():
    x = tone(24)
    assert split_chunks(x) == [(0, len(x))]


def test_chunks_are_contiguous_and_within_limit():
    rng = np.random.default_rng(0)
    x = (rng.standard_normal(200 * SR) * 0.1).astype(np.float32)  # 200 с сплошного шума
    chunks = split_chunks(x)
    assert chunks[0][0] == 0
    assert len(x) - chunks[-1][1] < HOP_SECONDS * SR  # теряется только хвост короче 30 мс
    for (_, end), (start, _) in zip(chunks, chunks[1:]):
        assert end == start  # подряд, без дыр и нахлёстов
    for start, end in chunks:
        assert 0 < end - start <= MAX_SAMPLES


def test_cuts_in_silence_not_in_sound():
    # звук 18 с, пауза 1 с, звук 15 с, пауза 1 с, звук 12 с
    x = np.concatenate([tone(18), quiet(1), tone(15), quiet(1), tone(12)])
    chunks = split_chunks(x)
    assert len(chunks) >= 2
    cut_seconds = [end / SR for _, end in chunks[:-1]]
    pauses = [(18, 19), (34, 35)]
    for cut in cut_seconds:
        assert any(a <= cut <= b for a, b in pauses), f"разрез на {cut:.2f} с попал в звук"
    for start, end in chunks:
        assert end - start <= MAX_SAMPLES


def test_last_chunk_is_not_a_scrap():
    x = tone(24.1)  # чуть длиннее предела: хвост не должен быть короче секунды
    chunks = split_chunks(x)
    assert len(chunks) == 2
    assert chunks[-1][1] - chunks[-1][0] >= SR
    assert all(end - start <= MAX_SAMPLES for start, end in chunks)


def test_silent_chunks_are_dropped():
    x = np.concatenate([tone(20), np.zeros(40 * SR, dtype=np.float32)])
    chunks = split_chunks(x)
    assert chunks, "кусок со звуком должен остаться"
    assert chunks[0][0] == 0
    assert all(np.abs(x[a:b]).max() > 0 for a, b in chunks)
    assert sum(b - a for a, b in chunks) < len(x)


def test_fully_silent_audio_gives_no_chunks():
    assert split_chunks(np.zeros(30 * SR, dtype=np.float32)) == []


def _ogg_opus(seconds: float) -> bytes:
    """Синтетическое «голосовое»: тон в ogg/opus 48 кГц моно, как у Telegram."""
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate=48000",
        "-ac", "1", "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1",
    ]
    return subprocess.run(cmd, capture_output=True, check=True).stdout


@needs_ffmpeg
def test_decode_ogg_opus_to_16k_mono():
    samples = decode_audio(_ogg_opus(2))
    assert samples.dtype == np.float32
    assert samples.ndim == 1
    assert abs(len(samples) / SR - 2.0) < 0.1  # 2 с при 16 кГц
    assert 0.01 < np.abs(samples).max() <= 1.0
    # тон 440 Гц сохранился после пересчёта частоты
    spectrum = np.abs(np.fft.rfft(samples[:SR]))
    assert abs(int(np.argmax(spectrum)) - 440) <= 2


@needs_ffmpeg
def test_decode_garbage_raises():
    with pytest.raises(RuntimeError):
        decode_audio(b"this is not audio at all")
