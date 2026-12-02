"""Разбор команд в переписке, периодов, форматов и метки `!!`."""

from datetime import datetime, timedelta, timezone

import pytest

from handlers.commands import parse_bot_export_args
from services.chat_commands import (
    ChatCommand, CommandError, Period, parse_chat_command, parse_export_args, parse_period,
    parse_sum_args, parse_switch, split_fix_marker,
)

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("text, expected", [
    (".export", ChatCommand("export")),
    (".export 7d json", ChatCommand("export", "7d json")),
    ("  .EXPORT   all  ", ChatCommand("export", "all")),
    (".fix", ChatCommand("fix")),
    (".t реквизиты", ChatCommand("t", "реквизиты")),
    (".sum 7d", ChatCommand("sum", "7d")),
    (".voice on", ChatCommand("voice", "on")),
    (".help", ChatCommand("help")),
    (".экспорт 30d", ChatCommand("export", "30d")),
    (".ш реквизиты", ChatCommand("t", "реквизиты")),
])
def test_commands_are_recognized(text, expected):
    assert parse_chat_command(text) == expected


@pytest.mark.parametrize("text", [
    None, "", "привет", "...ну да", ".env лежит в корне", ".exportx", "export 7d", "смотри .export",
    ". export", ".fix.", "/export 7d", "..help",
])
def test_ordinary_messages_are_not_commands(text):
    assert parse_chat_command(text) is None


def test_bare_template_command_is_a_command_without_name():
    assert parse_chat_command(".t") == ChatCommand("t", "")


@pytest.mark.parametrize("token, expected", [
    ("7d", Period("days", 7)), ("30D", Period("days", 30)), ("24h", Period("hours", 24)),
    ("100", Period("count", 100)), ("all", Period("all")), ("все", Period("all")),
    ("7д", Period("days", 7)),
    ("0", None), ("0d", None), ("md", None), ("7w", None), ("-5", None), ("99999d", None),
])
def test_parse_period(token, expected):
    assert parse_period(token) == expected


def test_period_bounds_and_labels():
    assert Period("days", 7).since(NOW) == NOW - timedelta(days=7)
    assert Period("hours", 24).since(NOW) == NOW - timedelta(hours=24)
    assert Period("count", 100).since(NOW) is None and Period("count", 100).limit == 100
    assert Period("all").since(NOW) is None and Period("all").limit is None
    assert [p.label for p in (Period("days", 7), Period("hours", 3), Period("count", 100),
                              Period("all"))] == ["7d", "3h", "100", "all"]


@pytest.mark.parametrize("arg, expected", [
    ("", (Period("days", 30), "md")),
    ("7d", (Period("days", 7), "md")),
    ("json", (Period("days", 30), "json")),
    ("100 txt", (Period("count", 100), "txt")),
    ("txt all", (Period("all"), "txt")),
])
def test_export_args(arg, expected):
    assert parse_export_args(arg) == expected


@pytest.mark.parametrize("arg", ["pdf", "7d 30d", "md json", "7d md лишнее"])
def test_export_args_errors(arg):
    with pytest.raises(CommandError):
        parse_export_args(arg)


def test_sum_args():
    assert parse_sum_args("") == Period("days", 7)
    assert parse_sum_args("3d") == Period("days", 3)
    with pytest.raises(CommandError):
        parse_sum_args("вчера")
    with pytest.raises(CommandError):
        parse_sum_args("7d md")


def test_switch():
    assert parse_switch("on") is True and parse_switch("OFF") is False
    assert parse_switch("") == "status"
    assert parse_switch("auto", allow_auto=True) is None
    for bad in ("auto", "maybe"):
        with pytest.raises(CommandError):
            parse_switch(bad)


@pytest.mark.parametrize("text, body", [
    ("превет как дела !!", "превет как дела"),
    ("превет\n!!", "превет"),
    ("превет !!  ", "превет"),
    ("две строки\nтекста !!", "две строки\nтекста"),
])
def test_fix_marker(text, body):
    assert split_fix_marker(text) == body


@pytest.mark.parametrize("text", [None, "", "!!", "Ура!!", "Ура !!!", "да! !!", "!! в начале", "ок!"])
def test_no_fix_marker(text):
    assert split_fix_marker(text) is None


@pytest.mark.parametrize("arg, expected", [
    ("2002", ("2002", Period("days", 30), "md")),
    ("@anna 7d", ("@anna", Period("days", 7), "md")),
    ("Анна Петрова all json", ("Анна Петрова", Period("all"), "json")),
    ("анна txt 100", ("анна", Period("count", 100), "txt")),
    ("100", ("100", Period("days", 30), "md")),          # одиночное число — id чата
    ("2002 100", ("2002", Period("count", 100), "md")),
])
def test_bot_chat_export_args(arg, expected):
    assert parse_bot_export_args(arg) == expected


def test_bot_chat_export_needs_chat():
    with pytest.raises(CommandError):
        parse_bot_export_args("")
