#!/usr/bin/env python3
"""Замер распознавания GigaAM внутри контейнера.

На вход — папка с аудио (ogg/opus, mp3, wav — всё, что понимает ffmpeg). На выход:
время загрузки модели, время распознавания каждого файла и пик памяти.

    python scripts/bench_asr.py /bench            # таблица
    python scripts/bench_asr.py /bench --text     # ещё и распознанный текст
    python scripts/bench_asr.py /bench --json     # одной строкой JSON в конце

Путь тот же, что у бота: ffmpeg → нарезка до 24 с → GigaAM. Число потоков берётся
из ASR_THREADS (по умолчанию 2). Пик памяти процесса (RSS) — это Python с моделью;
пик контейнера (cgroup) включает ещё и ffmpeg.
"""
import argparse
import json
import logging
import os
import resource
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import transcriber  # noqa: E402
from services.audio import SAMPLE_RATE, decode_audio, split_chunks  # noqa: E402


def rss_peak_mb() -> float:
    """Пик RSS процесса в МБ."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def rss_now_mb() -> float | None:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None


def cgroup_mb(name: str) -> float | None:
    """Память контейнера из cgroup v2: memory.peak / memory.current / memory.max."""
    try:
        value = open(f"/sys/fs/cgroup/{name}").read().strip()
        return None if value == "max" else int(value) / (1024 * 1024)
    except (OSError, ValueError):
        return None


def fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Замер распознавания GigaAM")
    parser.add_argument("folder", help="папка с аудиофайлами")
    parser.add_argument("--repeat", type=int, default=1, help="сколько раз прогнать каждый файл")
    parser.add_argument("--text", action="store_true", help="печатать распознанный текст")
    parser.add_argument("--json", action="store_true", help="в конце вывести итог одной строкой JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)

    files = sorted(
        os.path.join(args.folder, name)
        for name in os.listdir(args.folder)
        if not name.startswith(".") and os.path.isfile(os.path.join(args.folder, name))
    )
    if not files:
        sys.exit(f"В папке {args.folder} нет файлов")

    print(f"Потоков: {transcriber._threads()}, ядер видно: {os.cpu_count()}, "
          f"лимит памяти контейнера: {fmt(cgroup_mb('memory.max'))} МБ")

    started = time.monotonic()
    transcriber._load_model()
    load_s = time.monotonic() - started
    print(f"Загрузка модели: {load_s:.1f} с, RSS после загрузки: {fmt(rss_now_mb())} МБ, "
          f"пик RSS: {rss_peak_mb():.0f} МБ")

    started = time.monotonic()
    transcriber._warmup_sync()
    warmup_s = time.monotonic() - started
    print(f"Прогрев (1 с звука): {warmup_s:.1f} с\n")

    print(f"{'файл':<32} {'звук, с':>8} {'кусков':>6} {'ffmpeg, с':>9} {'распозн., с':>11} "
          f"{'скорость':>8} {'пик RSS, МБ':>11}")
    rows = []
    for path in files:
        data = open(path, "rb").read()
        for _ in range(args.repeat):
            t0 = time.monotonic()
            try:
                samples = decode_audio(data)
            except RuntimeError as e:
                print(f"{os.path.basename(path):<32} пропущен: {e}")
                break
            t1 = time.monotonic()
            text = transcriber._recognize(samples)
            t2 = time.monotonic()
            audio_s = len(samples) / SAMPLE_RATE
            row = dict(
                file=os.path.basename(path),
                audio_s=round(audio_s, 1),
                chunks=len(split_chunks(samples)),
                decode_s=round(t1 - t0, 2),
                asr_s=round(t2 - t1, 2),
                speed_x=round(audio_s / (t2 - t0), 1) if t2 > t0 else None,
                rss_peak_mb=round(rss_peak_mb()),
                chars=len(text),
            )
            rows.append(row)
            print(f"{row['file'][:32]:<32} {row['audio_s']:>8.1f} {row['chunks']:>6} {row['decode_s']:>9.2f} "
                  f"{row['asr_s']:>11.2f} {str(row['speed_x']) + 'x':>8} {row['rss_peak_mb']:>11}")
            if args.text:
                print(f"    {text}\n")

    summary = dict(
        threads=transcriber._threads(),
        model_load_s=round(load_s, 1),
        warmup_s=round(warmup_s, 1),
        rss_peak_mb=round(rss_peak_mb()),
        rss_now_mb=rss_now_mb() and round(rss_now_mb()),
        cgroup_peak_mb=cgroup_mb("memory.peak") and round(cgroup_mb("memory.peak")),
        cgroup_current_mb=cgroup_mb("memory.current") and round(cgroup_mb("memory.current")),
        files=rows,
    )
    print(f"\nИтог: загрузка модели {load_s:.1f} с; пик RSS процесса {summary['rss_peak_mb']} МБ; "
          f"RSS сейчас {fmt(summary['rss_now_mb'])} МБ; "
          f"пик памяти контейнера {fmt(summary['cgroup_peak_mb'])} МБ")
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
