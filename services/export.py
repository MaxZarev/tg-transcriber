"""Сборка выгрузок переписки: md, json, txt. Чистые функции — на вход строки из базы.

Строка сообщения — dict/Record с колонками messages (без raw) и, если есть,
sender_first_name / sender_last_name / sender_username (см. repo.export_messages).
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping

from services.chat_commands import parse_chat_command

# Москва без перехода на летнее время с 2014 года — постоянный сдвиг +3.
MSK = timezone(timedelta(hours=3), "MSK")

_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря")
_MEDIA = {
    "voice": "голосовое", "video_note": "кружок", "audio": "аудио", "animation": "GIF",
    "video": "видео", "sticker": "стикер", "document": "файл", "photo": "фото",
    "contact": "контакт", "venue": "место", "location": "геопозиция", "poll": "опрос",
    "dice": "кубик", "game": "игра", "invoice": "счёт", "story": "история",
    "paid_media": "платное медиа", "checklist": "список дел",
}
_SKIP_IN_JSON = ("raw", "tsv")


@dataclass(frozen=True)
class ExportFile:
    filename: str
    content: bytes
    count: int  # сколько сообщений вошло


def msk(moment: datetime) -> datetime:
    return moment.astimezone(MSK)


def chat_title(chat: Mapping | None) -> str:
    """Имя чата для людей: «Анна Петрова», название группы, @username или id."""
    if not chat:
        return "чат"
    name = " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p)
    return name or chat.get("title") or (f"@{chat['username']}" if chat.get("username") else None) \
        or f"чат {chat.get('id')}"


def is_command_noise(row: Mapping) -> bool:
    """Моя команда боту, которую он удалил из переписки, — в выгрузке это мусор."""
    return bool(row.get("is_outgoing") and row.get("deleted_at")
                and parse_chat_command(row.get("text")))


def clean_rows(rows: Iterable[Mapping]) -> list[dict]:
    return [dict(r) for r in rows if not is_command_noise(r)]


def sender_name(row: Mapping, chat: Mapping | None) -> str:
    if row.get("is_outgoing"):
        return "я"
    return (row.get("sender_first_name") or (chat or {}).get("first_name")
            or (chat or {}).get("title") or "собеседник")


def _duration(seconds: int | None) -> str:
    return f" {seconds // 60}:{seconds % 60:02d}" if seconds else ""


def message_body(row: Mapping) -> str:
    """Текст сообщения одной строкой данных: вложение в скобках, подпись, расшифровка."""
    parts: list[str] = []
    media = row.get("media_type")
    if media:
        parts.append(f"[{_MEDIA.get(media, media)}{_duration(row.get('duration'))}]")
    text = row.get("text") or row.get("caption")
    if text:
        parts.append(text)
    if row.get("transcript"):
        parts.append(row["transcript"])
    return " ".join(parts) or "[пустое сообщение]"


def message_marks(row: Mapping) -> list[str]:
    marks = []
    if row.get("edit_date"):
        marks.append("изменено")
    if row.get("deleted_at"):
        marks.append("удалено")
    return marks


def dialog_lines(rows: Iterable[Mapping], chat: Mapping | None) -> list[str]:
    """Строки вида «[10.11.2026 14:02] Анна: текст (изменено)» — для txt и для выжимки."""
    lines = []
    for row in rows:
        marks = message_marks(row)
        tail = f" ({', '.join(marks)})" if marks else ""
        stamp = msk(row["date"]).strftime("%d.%m.%Y %H:%M")
        lines.append(f"[{stamp}] {sender_name(row, chat)}: {message_body(row)}{tail}")
    return lines


def _header(chat: Mapping | None, period_title: str, count: int, now: datetime) -> list[str]:
    title = chat_title(chat)
    username = (chat or {}).get("username")
    if username and not title.startswith("@"):
        title += f" (@{username})"
    made = msk(now).strftime("%d.%m.%Y %H:%M")
    return [f"Переписка: {title}",
            f"Период: {period_title} · сообщений: {count} · выгружено {made} МСК"]


def build_markdown(rows: list[dict], chat: Mapping | None, period_title: str, now: datetime) -> str:
    head = _header(chat, period_title, len(rows), now)
    out = [f"# {head[0]}", "", head[1], "", "Время московское."]
    day = None
    for row in rows:
        local = msk(row["date"])
        if local.date() != day:
            day = local.date()
            out += ["", f"## {day.day} {_MONTHS[day.month - 1]} {day.year}, "
                        f"{_WEEKDAYS[day.weekday()]}", ""]
        marks = message_marks(row)
        tail = f" _({', '.join(marks)})_" if marks else ""
        body = message_body(row).replace("\n", "  \n")
        out.append(f"**{local:%H:%M} · {sender_name(row, chat)}:** {body}{tail}  ")
    return "\n".join(out) + "\n"


def build_text(rows: list[dict], chat: Mapping | None, period_title: str, now: datetime) -> str:
    return "\n".join(_header(chat, period_title, len(rows), now) + [""] + dialog_lines(rows, chat)) + "\n"


def build_json(rows: list[dict]) -> str:
    def plain(value):
        return value.isoformat() if isinstance(value, datetime) else value

    data = [{k: plain(v) for k, v in row.items() if k not in _SKIP_IN_JSON} for row in rows]
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def export_filename(chat: Mapping | None, period_label: str, fmt: str, now: datetime) -> str:
    name = re.sub(r"[^\w\-]+", "_", chat_title(chat), flags=re.UNICODE).strip("_")[:40] or "chat"
    return f"{name}_{period_label}_{msk(now):%Y-%m-%d}.{fmt}"


def build_export(rows: Iterable[Mapping], *, chat: Mapping | None, fmt: str,
                 period_label: str, period_title: str, now: datetime | None = None) -> ExportFile:
    """Файл выгрузки. rows — сообщения по порядку времени; fmt — md, json или txt."""
    now = now or datetime.now(timezone.utc)
    cleaned = clean_rows(rows)
    if fmt == "md":
        text = build_markdown(cleaned, chat, period_title, now)
    elif fmt == "json":
        text = build_json(cleaned)
    elif fmt == "txt":
        text = build_text(cleaned, chat, period_title, now)
    else:
        raise ValueError(f"неизвестный формат выгрузки: {fmt}")
    return ExportFile(export_filename(chat, period_label, fmt, now), text.encode("utf-8"),
                      len(cleaned))


def trim_to_budget(lines: list[str], max_chars: int) -> list[str]:
    """Оставляет самые свежие строки, которые помещаются в max_chars (старое отбрасывается)."""
    kept: list[str] = []
    total = 0
    for line in reversed(lines):
        total += len(line) + 1
        if total > max_chars and kept:
            break
        kept.append(line[:max_chars])
        if total > max_chars:
            break
    return kept[::-1]
