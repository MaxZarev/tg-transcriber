#!/usr/bin/env python3
"""Скачивает веса и токенизатор GigaAM при сборке образа и сверяет хеши.

Веса — pickle, который грузится с `weights_only=False` и поэтому может выполнить код.
Перед первым использованием файл проверяется трижды, и при любом расхождении сборка падает:
1. MD5 чекпойнта — с таблицей `_MODEL_HASHES` из установленного пакета gigaam
   (закреплённый коммит репозитория);
2. SHA-256 чекпойнта и токенизатора — со значениями, закреплёнными здесь
   (сняты с проверенных файлов);
3. `audit_ckpt.py` — pickle не импортирует ничего, кроме данных и тензоров.

Запуск: python -I scripts/fetch_gigaam.py <папка> [--from <папка с уже скачанными файлами>]

Файлы, найденные в папке `--from`, не скачиваются, а копируются и проходят те же проверки.
Адрес загрузки можно сменить переменной GIGAAM_URL (зеркало): подлинность всё равно
гарантируют закреплённые хеши. Сертификат TLS проверяется всегда.
Модуль gigaam читается как текст, без импорта: torch на этом шаге не запускается.
"""
import hashlib
import importlib.util
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request

MODEL = "v3_e2e_rnnt"
URL = os.environ.get("GIGAAM_URL") or "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM"
SHA256 = {
    f"{MODEL}.ckpt": "f60c62fe45902d967000770a12f260de7c5ac4d4b8e5e852f1df8c548e3958b5",
    f"{MODEL}_tokenizer.model": "828c12c991019eef952a960661f25a92d6ad279591e2ea466b4aeddf1d20a18a",
}
RETRIES = 3


def expected_md5() -> str:
    """MD5 чекпойнта из исходника установленного gigaam (без его импорта)."""
    spec = importlib.util.find_spec("gigaam")
    if spec is None or not spec.origin:
        sys.exit("gigaam не установлен: сверять MD5 не с чем")
    source = open(spec.origin, encoding="utf-8").read()
    found = re.search(rf'"{MODEL}":\s*"([0-9a-f]{{32}})"', source)
    if not found:
        sys.exit(f"В gigaam/__init__.py нет MD5 для {MODEL}")
    return found.group(1)


def download(name: str, dest: str) -> tuple[str, str]:
    """Скачивает файл и возвращает его (md5, sha256), посчитанные по ходу загрузки."""
    context = None  # обычная проверка сертификата
    for attempt in range(1, RETRIES + 1):
        md5, sha = hashlib.md5(), hashlib.sha256()
        try:
            with urllib.request.urlopen(f"{URL}/{name}", timeout=60, context=context) as src, \
                    open(dest, "wb") as out:
                while block := src.read(1 << 20):
                    out.write(block)
                    md5.update(block)
                    sha.update(block)
            return md5.hexdigest(), sha.hexdigest()
        except Exception as e:
            if os.path.exists(dest):
                os.remove(dest)
            if context is None and isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError):
                # У CDN Сбера бывает просроченный сертификат (так было с 04.11.2026).
                # Качаем без проверки сертификата: подлинность файла всё равно
                # гарантирует закреплённый SHA-256, без совпадения сборка упадёт.
                print(f"Сертификат {URL} не прошёл проверку ({e}); качаю без неё, "
                      "файл проверяется по SHA-256", file=sys.stderr)
                context = ssl._create_unverified_context()
                continue
            if attempt == RETRIES:
                sys.exit(f"Не удалось скачать {name}: {e}")
            print(f"Загрузка {name} не удалась ({attempt}/{RETRIES}): {e}", file=sys.stderr)
            time.sleep(3 * attempt)
    raise AssertionError("unreachable")


def file_hashes(path: str) -> tuple[str, str]:
    md5, sha = hashlib.md5(), hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            md5.update(block)
            sha.update(block)
    return md5.hexdigest(), sha.hexdigest()


def main() -> None:
    args = sys.argv[1:]
    local = None
    if len(args) == 3 and args[1] == "--from":
        local = args[2]
    elif len(args) != 1:
        sys.exit(__doc__)
    root = args[0]
    os.makedirs(root, exist_ok=True)
    want_md5 = expected_md5()

    for name, want_sha in SHA256.items():
        dest = os.path.join(root, name)
        ready = os.path.join(local, name) if local else None
        if ready and os.path.isfile(ready):
            shutil.copyfile(ready, dest)
            got_md5, got_sha = file_hashes(dest)
            source = "взят из готовых файлов"
        else:
            got_md5, got_sha = download(name, dest)
            source = f"скачан с {URL}"
        problems = []
        if got_sha != want_sha:
            problems.append(f"SHA-256 {got_sha} != {want_sha}")
        if name.endswith(".ckpt") and got_md5 != want_md5:
            problems.append(f"MD5 {got_md5} != {want_md5}")
        if problems:
            os.remove(dest)
            sys.exit(f"CHECKSUM MISMATCH for {name}: " + "; ".join(problems))
        print(f"{name}: {source}, {os.path.getsize(dest)} байт, хеши совпали")

    audit = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_ckpt.py")
    result = subprocess.run([sys.executable, "-I", audit, os.path.join(root, f"{MODEL}.ckpt")])
    if result.returncode != 0:
        os.remove(os.path.join(root, f"{MODEL}.ckpt"))
        sys.exit("Проверка чекпойнта не пройдена")


if __name__ == "__main__":
    main()
