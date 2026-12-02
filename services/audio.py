"""Подготовка звука для распознавания: декодирование через ffmpeg и нарезка на куски.

Нарезка: GigaAM принимает до 25 с
за вызов, поэтому запись режется подряд на куски до 24 с в самом тихом месте.
Ничего, кроме полной тишины, не выбрасывается.
"""
import subprocess

import numpy as np

SAMPLE_RATE = 16000
HOP_SECONDS = 0.03  # шаг измерения громкости
MIN_CHUNK_SECONDS = 14.0  # раньше этого места кусок не режем
MAX_CHUNK_SECONDS = 24.0  # жёсткий потолок длины куска
MIN_TAIL_SECONDS = 1.0  # не оставляем в конце огрызок короче секунды
SILENCE_DB = -70.0  # кусок тише этого уровня — пустой, пропускаем
FFMPEG_TIMEOUT = 120  # секунд на декодирование одного файла


def decode_audio(audio_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Декодирует аудио (ogg/opus и всё, что понимает ffmpeg) в моно float32 [-1, 1].

    Файл передаётся в ffmpeg через stdin и на диск не пишется.
    """
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(sample_rate),
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, input=audio_bytes, capture_output=True, timeout=FFMPEG_TIMEOUT)
    except FileNotFoundError as e:
        raise RuntimeError("ffmpeg не найден: он нужен для декодирования голосовых") from e
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"ffmpeg не смог декодировать аудио: {err}")
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def split_chunks(
    samples: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    min_seconds: float = MIN_CHUNK_SECONDS,
    max_seconds: float = MAX_CHUNK_SECONDS,
) -> list[tuple[int, int]]:
    """Возвращает границы кусков `(начало, конец)` в отсчётах, каждый не длиннее `max_seconds`.

    Место разреза — самая тихая точка между `min_seconds` и `max_seconds` от начала куска
    (громкость сглажена окном 0,3 с). Куски идут подряд без пропусков; полностью тихие
    куски в результат не попадают.
    """
    hop = int(HOP_SECONDS * sample_rate)
    n = len(samples) // hop  # хвост короче 30 мс отбрасывается
    if n == 0:
        return []

    frames = samples[: n * hop].reshape(n, hop).astype(np.float64)
    db = 20 * np.log10(np.sqrt(np.mean(frames**2, axis=1)) + 1e-9)
    smooth = np.convolve(db, np.ones(10) / 10, "same")

    lo = round(min_seconds / HOP_SECONDS)
    hi = round(max_seconds / HOP_SECONDS)
    tail = round(MIN_TAIL_SECONDS / HOP_SECONDS)

    cuts = [0]
    a = 0
    while n - a > hi:
        end = min(a + hi, n - tail)  # оставляем последнему куску хотя бы секунду
        c = a + lo + int(np.argmin(smooth[a + lo : end + 1]))
        cuts.append(c)
        a = c
    cuts.append(n)

    chunks = []
    for a, b in zip(cuts, cuts[1:]):
        if b <= a or db[a:b].max() < SILENCE_DB:
            continue
        chunks.append((a * hop, b * hop))
    return chunks
