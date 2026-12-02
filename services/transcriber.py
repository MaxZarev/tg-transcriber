"""Распознавание голосовых.

Основной движок — GigaAM v3 `v3_e2e_rnnt` (с пунктуацией) на CPU прямо в контейнере:
запись никуда не уходит. Deepgram (облако) остаётся запасным путём, если GigaAM упал
и задан `DEEPGRAM_API_KEY`, либо основным при `ASR_ENGINE=deepgram`.

Тяжёлые библиотеки (torch, gigaam) подключаются только при первом обращении к GigaAM,
поэтому при `ASR_ENGINE=deepgram` они в память не попадают.
"""
import asyncio
import contextvars
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_DELAY = 2  # базовая пауза между попытками Deepgram (растёт с номером попытки)

GIGAAM_MODEL = "v3_e2e_rnnt"
ENGINES = ("gigaam", "deepgram")

# Одно голосовое за раз, в отдельном потоке,
# чтобы не блокировать цикл событий бота.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
_semaphore = asyncio.Semaphore(1)
_model = None
_model_lock = threading.Lock()


def _engine() -> str:
    engine = os.environ.get("ASR_ENGINE", "gigaam").strip().lower() or "gigaam"
    if engine not in ENGINES:
        logger.warning("Unknown ASR_ENGINE=%r, using gigaam", engine)
        return "gigaam"
    return engine


def _threads() -> int:
    try:
        return max(1, int(os.environ.get("ASR_THREADS", "2")))
    except ValueError:
        return 2


def _model_dir() -> str:
    return os.environ.get("GIGAAM_MODEL_DIR", "/opt/gigaam")


# --- GigaAM -----------------------------------------------------------------

def _load_model():
    """Грузит GigaAM один раз на процесс. Вызывается из рабочего потока."""
    global _model
    with _model_lock:
        if _model is not None:
            return _model

        ckpt_path = os.path.join(_model_dir(), f"{GIGAAM_MODEL}.ckpt")
        tokenizer_path = os.path.join(_model_dir(), f"{GIGAAM_MODEL}_tokenizer.model")
        for path in (ckpt_path, tokenizer_path):
            # Веса кладутся в образ при сборке (со сверкой хешей). В работе ничего не качаем.
            if not os.path.isfile(path):
                raise FileNotFoundError(f"Нет файла модели GigaAM: {path}")

        started = time.monotonic()
        import gigaam
        import torch

        torch.set_num_threads(_threads())

        # То же, что gigaam.load_model(), но без скачивания и без чтения чекпойнта
        # целиком в память ради MD5 (файл уже сверен при сборке образа): mmap даёт
        # заметно меньший пик памяти при старте.
        # weights_only=False выполняет pickle — допустимо только для сверенного файла.
        cpu = torch.device("cpu")
        checkpoint = torch.load(ckpt_path, map_location="cpu", weights_only=False, mmap=True)
        cfg = checkpoint["cfg"]
        gigaam._apply_flash_policy(cfg, False, cpu)
        cfg.decoding.model_path = tokenizer_path
        model = gigaam.GigaAMASR(cfg)
        model.load_state_dict(checkpoint["state_dict"])
        cfg.model_name = GIGAAM_MODEL
        del checkpoint
        _model = gigaam._finalize_model(model, False, cpu)
        logger.info(
            "GigaAM %s loaded in %.1fs (threads=%d)",
            GIGAAM_MODEL, time.monotonic() - started, torch.get_num_threads(),
        )
        return _model


def _recognize(samples) -> str:
    """Распознаёт уже декодированный звук (16 кГц, моно, float32): нарезка и склейка текста."""
    import torch

    from services.audio import split_chunks

    model = _load_model()
    parts = []
    for start, end in split_chunks(samples):
        wav = torch.from_numpy(samples[start:end].copy()).unsqueeze(0)
        length = torch.full([1], wav.shape[-1])
        with torch.inference_mode():
            encoded, encoded_len = model.forward(wav, length)
            text = model._decode(encoded, encoded_len, length)[0][0]
        if text and text.strip():
            parts.append(text.strip())
    return " ".join(parts)


def _gigaam_sync(audio_bytes: bytes) -> str:
    from services.audio import SAMPLE_RATE, decode_audio

    started = time.monotonic()
    samples = decode_audio(audio_bytes)
    text = _recognize(samples)
    logger.info(
        "GigaAM: %.1fs of audio recognized in %.1fs",
        len(samples) / SAMPLE_RATE, time.monotonic() - started,
    )
    return text


def _warmup_sync() -> None:
    import numpy as np

    from services.audio import SAMPLE_RATE

    # Короткий тихий шум: прогоняет все слои, чтобы первое голосовое не ждало.
    noise = (np.random.default_rng(0).standard_normal(SAMPLE_RATE) * 1e-3).astype(np.float32)
    _recognize(noise)


async def _transcribe_gigaam(audio_bytes: bytes) -> str:
    async with _semaphore:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_executor, _gigaam_sync, audio_bytes)


async def warmup(_application=None) -> None:
    """Грузит и прогревает модель при старте бота (хук `post_init`).

    Ошибка прогрева бота не останавливает: распознавание попробует загрузить модель
    снова и при неудаче уйдёт на запасной путь.
    """
    if _engine() != "gigaam":
        logger.info("ASR engine: deepgram (GigaAM is not loaded)")
        return
    try:
        async with _semaphore:
            await asyncio.get_running_loop().run_in_executor(_executor, _warmup_sync)
    except Exception as e:
        logger.error("GigaAM warmup failed: %s", e, exc_info=True)


# --- Deepgram ---------------------------------------------------------------

def _client():
    from deepgram import AsyncDeepgramClient

    return AsyncDeepgramClient(api_key=os.environ["DEEPGRAM_API_KEY"])


async def _transcribe_once(audio_bytes: bytes) -> str:
    response = await _client().listen.v1.media.transcribe_file(
        request=audio_bytes,
        model="nova-3",
        language="ru",
        smart_format=True,
    )
    return response.results.channels[0].alternatives[0].transcript


async def _transcribe_deepgram(audio_bytes: bytes) -> str:
    """Deepgram nova-3 с повторными попытками.

    Повтор выполняется и при ошибке запроса, и при пустом результате
    (пустой ответ часто оказывается разовым сбоем распознавания).
    Бросает исключение, только если все попытки завершились ошибкой сервиса.
    """
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            text = await _transcribe_once(audio_bytes)
            last_error = None  # ответ получили — это не ошибка сервиса
            if text.strip():
                return text
            logger.warning("Transcription attempt %d/%d: empty result", attempt, MAX_RETRIES)
        except Exception as e:
            last_error = e
            logger.warning("Transcription attempt %d/%d failed: %s", attempt, MAX_RETRIES, e)
        if attempt < MAX_RETRIES:
            await asyncio.sleep(RETRY_DELAY * attempt)

    if last_error is not None:
        raise last_error
    return ""


# --- Общий вход -------------------------------------------------------------

# Каким движком распознано последнее голосовое в текущей задаче: правка через LLM
# нужна только после Deepgram, GigaAM отдаёт готовый текст с пунктуацией.
_last_engine: contextvars.ContextVar[str | None] = contextvars.ContextVar("asr_last_engine", default=None)


def last_engine() -> str | None:
    return _last_engine.get()


async def transcribe(audio_bytes: bytes) -> str:
    """Распознаёт голосовое. Возвращает текст; "" — если речи в записи нет.

    `ASR_ENGINE=gigaam` (по умолчанию): GigaAM локально. Если он упал и задан
    `DEEPGRAM_API_KEY` — запасной путь через Deepgram; если ключа нет — исключение.
    `ASR_ENGINE=deepgram`: сразу Deepgram, GigaAM не загружается.
    """
    if _engine() == "deepgram":
        _last_engine.set("deepgram")
        return await _transcribe_deepgram(audio_bytes)

    try:
        text = await _transcribe_gigaam(audio_bytes)
        _last_engine.set("gigaam")
        return text
    except Exception as e:
        if not os.environ.get("DEEPGRAM_API_KEY"):
            raise
        logger.error("GigaAM failed (%s), falling back to Deepgram", e, exc_info=True)
        _last_engine.set("deepgram")
        return await _transcribe_deepgram(audio_bytes)
