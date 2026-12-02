"""Сборка выгрузок: md, json, txt — без базы, на готовых строках."""

import json
from datetime import datetime, timezone

import pytest

from services.export import (
    build_export, chat_title, dialog_lines, is_command_noise, trim_to_budget,
)

CHAT = {"id": 2002, "type": "private", "first_name": "Анна", "last_name": "Петрова",
        "username": "anna", "title": None}
NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def row(message_id: int, date: datetime, *, out: bool = False, **fields) -> dict:
    base = {
        "id": message_id, "chat_id": 2002, "message_id": message_id, "is_outgoing": out,
        "date": date, "edit_date": None, "text": None, "caption": None, "media_type": None,
        "duration": None, "transcript": None, "deleted_at": None, "source": "bot",
        "sender_first_name": "Иван" if out else "Анна",
    }
    return {**base, **fields}


ROWS = [
    row(1, at(9, 20, 30), text="Здравствуйте"),                       # 23:30 МСК 9 ноября
    row(2, at(9, 21, 5), out=True, text="Добрый день", edit_date=at(9, 21, 6)),  # уже 10 ноября
    row(3, at(10, 8, 0), media_type="voice", duration=65, transcript="Перезвоните мне"),
    row(4, at(10, 8, 1), out=True, text="лишнее", deleted_at=at(10, 8, 2)),
    row(5, at(10, 8, 3), out=True, text=".export 7d", deleted_at=at(10, 8, 3)),  # команда боту
    row(6, at(10, 8, 4), media_type="photo", caption="Смотрите\nвот счёт"),
]


def export(fmt: str):
    return build_export(ROWS, chat=CHAT, fmt=fmt, period_label="7d", period_title="за 7 дн.",
                        now=NOW)


def test_markdown_export():
    file = export("md")
    text = file.content.decode()

    assert file.filename == "Анна_Петрова_7d_2026-11-11.md" and file.count == 5
    assert text.startswith("# Переписка: Анна Петрова (@anna)\n")
    assert "Период: за 7 дн. · сообщений: 5 · выгружено 11.11.2026 15:00 МСК" in text
    # дни считаются по Москве: 20:30 UTC — это ещё 9-е, 21:05 UTC — уже 10-е
    assert text.index("## 9 ноября 2026, понедельник") < text.index("**23:30 · Анна:** Здравствуйте")
    assert text.index("## 10 ноября 2026, вторник") < text.index("**00:05 · я:** Добрый день _(изменено)_")
    assert text.count("## ") == 2
    assert "**11:00 · Анна:** [голосовое 1:05] Перезвоните мне" in text
    assert "**11:01 · я:** лишнее _(удалено)_" in text
    assert "**11:04 · Анна:** [фото] Смотрите  \nвот счёт" in text
    assert ".export" not in text


def test_text_export():
    file = export("txt")
    lines = file.content.decode().splitlines()

    assert file.filename.endswith(".txt")
    assert lines[0] == "Переписка: Анна Петрова (@anna)"
    assert "[09.11.2026 23:30] Анна: Здравствуйте" in lines
    assert "[10.11.2026 00:05] я: Добрый день (изменено)" in lines
    assert "[10.11.2026 11:01] я: лишнее (удалено)" in lines
    assert not any(".export" in line for line in lines)


def test_json_export():
    rows = [{**r, "raw": {"secret": 1}, "tsv": "x"} for r in ROWS]
    file = build_export(rows, chat=CHAT, fmt="json", period_label="all",
                        period_title="вся переписка", now=NOW)
    data = json.loads(file.content)

    assert [m["message_id"] for m in data] == [1, 2, 3, 4, 6]
    assert all("raw" not in m and "tsv" not in m for m in data)
    assert data[0]["date"] == "2026-11-09T20:30:00+00:00" and data[0]["text"] == "Здравствуйте"
    assert data[2]["transcript"] == "Перезвоните мне" and data[3]["deleted_at"] is not None


def test_unknown_format_and_empty():
    with pytest.raises(ValueError):
        export("pdf")
    assert build_export([], chat=CHAT, fmt="md", period_label="7d", period_title="за 7 дн.",
                        now=NOW).count == 0


def test_command_noise_is_only_my_deleted_commands():
    assert is_command_noise(ROWS[4])
    assert not is_command_noise({**ROWS[4], "deleted_at": None})   # не удалилась — видна в чате
    assert not is_command_noise({**ROWS[4], "is_outgoing": False})  # собеседник написал «.export»
    assert not is_command_noise(ROWS[3])


def test_chat_title_fallbacks():
    assert chat_title(CHAT) == "Анна Петрова"
    assert chat_title({"id": -1, "title": "Группа"}) == "Группа"
    assert chat_title({"id": 5, "username": "bob"}) == "@bob"
    assert chat_title({"id": 5}) == "чат 5"


def test_trim_keeps_newest_lines():
    lines = dialog_lines([r for r in ROWS if not r["deleted_at"]], CHAT)
    assert trim_to_budget(lines, 10_000) == lines
    kept = trim_to_budget(lines, len(lines[-1]) + len(lines[-2]) + 2)
    assert kept == lines[-2:]
    assert trim_to_budget(["x" * 100], 10) == ["x" * 10]  # одна огромная строка обрезается
