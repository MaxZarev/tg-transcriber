# Образ собирается под linux/amd64 (колёса есть и для arm64).
# Версии сверены 2026-11-11: PyPI, download.pytorch.org/whl/cpu, Docker Hub.

# Пустая заглушка. Если веса уже скачаны, их можно подставить вместо загрузки:
#   docker build --build-context gigaam-weights=<папка с v3_e2e_rnnt.ckpt и токенизатором> .
# Подставленные файлы проходят те же проверки хешей.
FROM scratch AS gigaam-weights

FROM python:3.13.18-slim-trixie

# ffmpeg декодирует голосовые (ogg/opus) в 16 кГц моно.
# Свежие корневые сертификаты (eMudhra, 10.2026).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# torch только в CPU-сборке: обычное колесо с PyPI тянет гигабайты библиотек CUDA.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    torch==2.15.0 torchaudio==2.11.0

# GigaAM с закреплённого коммита.
# --no-deps: onnx и onnxruntime из его зависимостей боту не нужны (только экспорт моделей),
# остальные зависимости перечислены в requirements-asr.txt.
ARG GIGAAM_COMMIT=7447938d791c4f3e643386ee22c33777004293a5
COPY requirements-asr.txt .
RUN pip install --no-cache-dir -r requirements-asr.txt \
    && pip install --no-cache-dir --no-deps \
       "https://github.com/salute-developers/GigaAM/archive/${GIGAAM_COMMIT}.tar.gz"

# Веса и токенизатор кладём в образ при сборке: сверка MD5/SHA-256 и проверка pickle.
# При любом расхождении сборка падает. В работе бот ничего не скачивает.
# GIGAAM_URL — откуда качать (по умолчанию CDN Сбера); можно указать зеркало.
ENV GIGAAM_MODEL_DIR=/opt/gigaam
ARG GIGAAM_URL=https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM
COPY scripts/fetch_gigaam.py scripts/audit_ckpt.py /opt/build/
RUN --mount=type=bind,from=gigaam-weights,target=/mnt/gigaam-weights \
    GIGAAM_URL="$GIGAAM_URL" python -I /opt/build/fetch_gigaam.py "$GIGAAM_MODEL_DIR" --from /mnt/gigaam-weights

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONUNBUFFERED=1
CMD ["python", "main.py"]
