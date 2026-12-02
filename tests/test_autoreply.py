"""Этап 7: автоответы — условия правил, часы и дни, пауза, не боты, не мои, управление /rules."""

import time as clock
from datetime import datetime, time, timedelta, timezone

import pytest

import main
from db import repo
from handlers import archive, autoreply, commands
from services import autoreply as rules
from services import owner
from services.chat_commands import CommandError

from tests.conftest import (
    CONNECTION_ID, OWNER, OWNER_ID, PEER, PEER_ID, ReadyDatabase, RecordingBot, bot_chat_update,
    business_update, connection_update, make_context, message_dict, user_dict,
)


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    """Ноябрь 2026: 9-е — понедельник. Москва = UTC+3."""
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def rule(**fields) -> dict:
    base = {"id": 1, "name": "тест", "is_enabled": True, "chat_id": None, "match_type": "keywords",
            "pattern": "цена, сколько стоит", "active_from": None, "active_to": None,
            "weekdays": None, "timezone": "Europe/Moscow", "reply_text": "Здравствуйте, {name}!",
            "cooldown_seconds": 21600, "priority": 0}
    return {**base, **fields}


# --- Условие по тексту --------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Какая цена?", True), ("ЦЕНА", True), ("а цены какие", False), ("Сколько  стоит", False),
    ("подскажите, сколько стоит доставка", True), ("привет", False), ("", False),
])
def test_keywords(text, expected):
    assert rules.text_matches(rule(), text) is expected


def test_keywords_match_part_of_word_and_ignore_yo():
    assert rules.text_matches(rule(pattern="цен"), "какие цены")
    assert rules.text_matches(rule(pattern="счёт"), "пришлите счет")
    assert rules.text_matches(rule(pattern="счет"), "Пришлите СЧЁТ")
    assert not rules.text_matches(rule(pattern=" , ,"), "что угодно")


def test_regex():
    r = rule(match_type="regex", pattern=r"^(привет|здравствуйте)\b")
    assert rules.text_matches(r, "Здравствуйте, вы работаете?")
    assert not rules.text_matches(r, "а, привет")
    assert not rules.text_matches(rule(match_type="regex", pattern="(незакрытая"), "текст")


def test_heavy_regex_is_cut_off_by_timeout(caplog):
    heavy = rule(match_type="regex", pattern=r"(x+x+)+y")
    started = clock.monotonic()
    assert rules.text_matches(heavy, "x" * 5000) is False
    assert clock.monotonic() - started < 1.5
    assert "не уложилось" in caplog.text
    # слишком длинное выражение из базы не запускается вовсе
    assert rules.text_matches(rule(match_type="regex", pattern="a" * 201), "a" * 300) is False


# --- Часы и дни (по Москве) ---------------------------------------------------------

@pytest.mark.parametrize("fields, now, expected", [
    ({}, utc(9, 12), True),
    ({"active_from": time(9), "active_to": time(18)}, utc(9, 6), True),     # 09:00 МСК
    ({"active_from": time(9), "active_to": time(18)}, utc(9, 5, 59), False),
    ({"active_from": time(9), "active_to": time(18)}, utc(9, 15), False),   # 18:00 — уже нет
    ({"active_from": time(22), "active_to": time(8)}, utc(9, 20), True),    # 23:00, через полночь
    ({"active_from": time(22), "active_to": time(8)}, utc(9, 2), True),     # 05:00
    ({"active_from": time(22), "active_to": time(8)}, utc(9, 9), False),    # 12:00
    ({"active_from": time(9), "active_to": time(9)}, utc(9, 1), True),      # одинаковые — весь день
    ({"weekdays": [1, 2, 3, 4, 5]}, utc(9, 12), True),                      # понедельник
    ({"weekdays": [6, 7]}, utc(9, 12), False),
    ({"weekdays": [2]}, utc(9, 21, 30), True),      # 00:30 вторника по Москве, хотя в UTC понедельник
    ({"weekdays": [1]}, utc(9, 21, 30), False),
    ({"timezone": "Нет/Такой", "active_from": time(9), "active_to": time(18)}, utc(9, 6), True),
    ({"timezone": "Asia/Vladivostok", "active_from": time(9), "active_to": time(18)}, utc(9, 6), True),
])
def test_active_hours_and_days(fields, now, expected):
    assert rules.is_active_at(rule(**fields), now) is expected


def test_pick_first_matching_rule():
    ordered = [
        rule(id=1, is_enabled=False),
        rule(id=2, chat_id=999),
        rule(id=3, weekdays=[7]),
        rule(id=4, pattern="доставка"),
        rule(id=5, chat_id=PEER_ID),
        rule(id=6),
    ]
    assert rules.pick_rule(ordered, PEER_ID, "цена?", utc(9, 12))["id"] == 5
    assert rules.pick_rule(ordered, PEER_ID, "доставка и цена", utc(9, 12))["id"] == 4
    assert rules.pick_rule(ordered, 111, "цена?", utc(9, 12))["id"] == 6
    assert rules.pick_rule(ordered, PEER_ID, "привет", utc(9, 12)) is None


def test_render_reply():
    assert rules.render_reply(rule(), "Анна") == "Здравствуйте, Анна!"
    assert rules.render_reply(rule(), None) == "Здравствуйте, !"
    assert rules.render_reply(rule(reply_text=None, template_text="Из шаблона, {name}"), "Анна") == "Из шаблона, Анна"
    assert rules.render_reply(rule(reply_text=None), "Анна") == ""
    assert rules.render_reply(rule(reply_text="{name.__class__} {0}"), "Анна") == "{name.__class__} {0}"


# --- Разбор /rules add --------------------------------------------------------------

def test_parse_minimal_rule():
    spec = rules.parse_rule_spec("цена | Цена, сколько стоит | Здравствуйте, {name}!\nПрайс: a | b")
    assert spec == rules.RuleSpec(name="цена", match_type="keywords", pattern="цена, сколько стоит",
                                  reply_text="Здравствуйте, {name}!\nПрайс: a | b")
    assert spec.cooldown_seconds == 6 * 3600 and spec.chat_query is None


def test_parse_rule_with_all_options():
    spec = rules.parse_rule_spec(
        "ночь чат=@anna часы=22:00-8 дни=пт-пн,ср пауза=30м приоритет=10 | re:^привет | Сплю")
    assert (spec.chat_query, spec.active_from, spec.active_to) == ("@anna", time(22), time(8))
    assert spec.weekdays == (1, 3, 5, 6, 7) and spec.cooldown_seconds == 1800
    assert (spec.priority, spec.match_type, spec.pattern) == (10, "regex", "^привет")


@pytest.mark.parametrize("value, expected", [("0", 0), ("90с", 90), ("6ч", 21600), ("1д", 86400),
                                             ("2h", 7200)])
def test_parse_pause(value, expected):
    assert rules.parse_pause(value) == expected


@pytest.mark.parametrize("arg", [
    "", "только имя", "имя | условие", "имя | | ответ", "имя | слово | ", "чат=1 | слово | ответ",
    "имя цвет=красный | слово | ответ", "имя часы=25 | слово | ответ", "имя часы=9 | слово | ответ",
    "имя дни=пн-хз | слово | ответ", "имя пауза=6 | слово | ответ", "имя пауза=99д | слово | ответ",
    "имя приоритет=высокий | слово | ответ", "имя | re:(незакрытая | ответ", "имя | re: | ответ",
    "имя | re:" + "a" * 201 + " | ответ", "x" * 33 + " | слово | ответ",
    "имя | слово | " + "я" * 4097,
])
def test_parse_rule_errors(arg):
    with pytest.raises(CommandError):
        rules.parse_rule_spec(arg)


def test_describe_rule():
    text = rules.describe_rule(rule(id=3, name="ночь", active_from=time(22), active_to=time(8),
                                    weekdays=[1, 2], priority=5, chat_id=PEER_ID), "Анна Петрова")
    assert "#3 [вкл] ночь · приоритет 5" in text and "слова: цена, сколько стоит" in text
    assert "Анна Петрова · 22:00–08:00 · пн, вт · пауза 6 ч" in text
    assert "все чаты · круглосуточно · все дни · пауза 30 мин" in rules.describe_rule(
        rule(cooldown_seconds=1800, is_enabled=False))


# --- Обработчик ---------------------------------------------------------------------

def fresh() -> int:
    return int(clock.time())


async def add_rule(pool, **fields) -> int:
    row = {"name": "цена", "owner_id": OWNER_ID, "match_type": "keywords", "pattern": "цена",
           "reply_text": "{name}, прайс на сайте", **fields}
    return await repo.add_rule(pool, row)


async def incoming(context, text="Какая цена?", message_id=10, sender=PEER, **fields):
    update = business_update(message_dict(message_id, sender, text=text, date=fresh(), **fields))
    await archive.archive_message_handler(update, context)
    await autoreply.autoreply_handler(update, context)


async def test_incoming_message_gets_reply(pool):
    context = make_context(pool)
    await add_rule(pool)
    await incoming(context)

    assert context.bot.sent == [{"chat_id": PEER_ID, "text": "Анна, прайс на сайте",
                                 "business_connection_id": CONNECTION_ID}]
    saved = await repo.get_message(pool, PEER_ID, 501)
    assert saved["text"] == "Анна, прайс на сайте" and saved["is_outgoing"] is True


async def test_caption_matches_too(pool):
    context = make_context(pool)
    await add_rule(pool)
    update = business_update(message_dict(
        10, PEER, caption="цена?", date=fresh(),
        photo=[{"file_id": "p", "file_unique_id": "pu", "width": 1, "height": 1}]))
    await autoreply.autoreply_handler(update, context)
    assert len(context.bot.sent) == 1


async def test_pause_between_fires_in_one_chat(pool):
    context = make_context(pool)
    rule_id = await add_rule(pool, cooldown_seconds=3600)
    await incoming(context, message_id=10)
    await incoming(context, message_id=11)
    assert len(context.bot.sent) == 1  # второе — пауза

    await pool.execute("UPDATE auto_rule_state SET last_fired_at = now() - interval '61 minutes'")
    await incoming(context, message_id=12)
    assert len(context.bot.sent) == 2
    state = await pool.fetchrow("SELECT * FROM auto_rule_state WHERE rule_id = $1", rule_id)
    assert state["chat_id"] == PEER_ID
    assert datetime.now(timezone.utc) - state["last_fired_at"] < timedelta(seconds=10)


async def test_pause_is_per_chat_and_claim_is_atomic(pool):
    rule_id = await add_rule(pool)
    now = datetime.now(timezone.utc)
    assert await repo.claim_rule_fire(pool, rule_id, PEER_ID, now, 3600) is True
    assert await repo.claim_rule_fire(pool, rule_id, PEER_ID, now + timedelta(minutes=59), 3600) is False
    assert await repo.claim_rule_fire(pool, rule_id, 4004, now, 3600) is True  # другой чат
    assert await repo.claim_rule_fire(pool, rule_id, PEER_ID, now + timedelta(hours=1), 3600) is True
    assert await repo.claim_rule_fire(pool, rule_id, PEER_ID, now + timedelta(hours=1), 0) is True


async def test_first_rule_by_priority_wins_and_paused_rule_means_silence(pool):
    context = make_context(pool)
    await add_rule(pool, name="общее", pattern="цена, привет", reply_text="общий ответ")
    await add_rule(pool, name="важное", reply_text="важный ответ", priority=5)
    await incoming(context, message_id=10)
    await incoming(context, message_id=11)                    # «важное» на паузе — молчим
    await incoming(context, "привет", message_id=12)          # подходит только «общее»

    assert context.bot.texts(PEER_ID) == ["важный ответ", "общий ответ"]


@pytest.mark.parametrize("update_fields, sender", [
    ({}, OWNER),                                                              # моё сообщение
    ({}, {**PEER, "is_bot": True}),                                           # бот
    ({"sender_business_bot": {"id": 999, "is_bot": True, "first_name": "Б"}}, OWNER),
    ({"via_bot": {"id": 998, "is_bot": True, "first_name": "Inline"}}, PEER),
])
async def test_no_reply_to_me_and_bots(pool, update_fields, sender):
    context = make_context(pool)
    await add_rule(pool)
    await incoming(context, sender=sender, **update_fields)
    assert context.bot.sent == []


async def test_no_reply_cases(pool, monkeypatch):
    await add_rule(pool)

    stale = make_context(pool)
    old = business_update(message_dict(10, PEER, text="цена", date=fresh() - 11 * 60))
    await autoreply.autoreply_handler(old, stale)
    assert stale.bot.sent == []                                    # несвежее сообщение

    await incoming(make_context(pool), "привет")                   # условие не подошло
    no_right = make_context(pool, RecordingBot(rights={"can_delete_all_messages": True}))
    owner.clear_cache()
    await pool.execute("DELETE FROM business_connections")
    await incoming(no_right)
    assert no_right.bot.sent == []                                 # нет права отвечать

    owner.clear_cache()
    await pool.execute("DELETE FROM business_connections")
    unknown = RecordingBot()
    unknown.connections = {}
    ctx = make_context(pool, unknown)
    await incoming(ctx)
    assert unknown.sent == []                                      # владелец неизвестен

    off = make_context(None)
    await incoming(off)
    assert off.bot.sent == []                                      # архив выключен

    monkeypatch.setenv("OWNER_USER_IDS", "555")
    owner.clear_cache()
    foreign = make_context(pool)
    await autoreply.autoreply_handler(
        business_update(message_dict(11, PEER, text="цена", date=fresh())), foreign)
    assert foreign.bot.sent == []                                  # подключение не из белого списка
    assert await pool.fetchval("SELECT count(*) FROM auto_rule_state") == 0


async def test_disabled_rule_other_chat_and_other_owner(pool):
    context = make_context(pool)
    await repo.upsert_chat(pool, {"id": 4004, "type": "private", "first_name": "Борис"})
    disabled = await add_rule(pool, name="выкл")
    await repo.set_rule_enabled(pool, disabled, OWNER_ID, False)
    await add_rule(pool, name="другой чат", chat_id=4004)
    await add_rule(pool, name="чужое", owner_id=777)
    await incoming(context)
    assert context.bot.sent == []

    await add_rule(pool, name="этот чат", chat_id=PEER_ID, reply_text="только вам")
    await incoming(context, message_id=11)
    assert context.bot.texts(PEER_ID) == ["только вам"]


async def test_telegram_refusal_is_reported_to_owner(pool):
    bot = RecordingBot()
    original = bot.send_message

    async def send_message(**kwargs):
        if kwargs.get("business_connection_id"):
            from telegram.error import BadRequest
            raise BadRequest("Business peer usage missing")
        return await original(**kwargs)

    bot.send_message = send_message
    context = make_context(pool, bot)
    await add_rule(pool)
    await incoming(context)
    assert "автоответ «цена» не отправлен" in bot.texts(OWNER_ID)[0]


# --- Порядок обработчиков в приложении ------------------------------------------------

async def test_application_order_commands_before_autoreply(pool, monkeypatch):
    app = main.build_application("123456:TEST-TOKEN")
    assert list(app.handlers) == [archive.ARCHIVE_GROUP, 0, autoreply.AUTOREPLY_GROUP]
    await owner.remember_connection(connection_update(
        rights={"can_reply": True, "can_delete_all_messages": True}).business_connection, pool)
    app.bot_data[archive.DB_KEY] = ReadyDatabase(pool)
    app._initialized = True
    bot = RecordingBot()
    monkeypatch.setattr(type(app), "bot", property(lambda self: bot))
    await add_rule(pool, pattern="help, цена", reply_text="автоответ", cooldown_seconds=0)

    def update(message_id, sender, text):
        return business_update(message_dict(message_id, sender, text=text, date=fresh()))

    await app.process_update(update(10, OWNER, ".help"))        # команда владельца: без автоответа
    assert bot.texts(PEER_ID) == [] and bot.deleted == [[10]]

    await app.process_update(update(11, OWNER, "цена такая-то"))  # моё обычное сообщение
    assert bot.texts(PEER_ID) == []

    await app.process_update(update(12, PEER, ".help"))         # чужая «команда» — обычное входящее
    assert bot.texts(PEER_ID) == ["автоответ"] and bot.deleted == [[10]]
    assert (await repo.get_message(pool, PEER_ID, 12))["text"] == ".help"

    await app.process_update(update(13, PEER, "какая цена?"))
    assert bot.texts(PEER_ID) == ["автоответ", "автоответ"]


# --- /rules в чате бота ---------------------------------------------------------------

@pytest.fixture
async def bot_chat(pool):
    context = make_context(pool)
    await owner.remember_connection(connection_update().business_connection, pool)
    await repo.upsert_chat(pool, {"id": PEER_ID, "type": "private", "first_name": "Анна",
                                  "last_name": "Петрова", "username": "anna",
                                  "business_connection_id": CONNECTION_ID})
    return context


async def rules_command(context, text, sender=OWNER) -> str | None:
    before = len(context.bot.sent)
    await commands.rules_handler(bot_chat_update(text, sender), context)
    return context.bot.sent[-1]["text"] if len(context.bot.sent) > before else None


async def test_rules_add_list_toggle_delete(bot_chat, pool):
    assert "Правил автоответа пока нет" in await rules_command(bot_chat, "/rules")
    added = await rules_command(
        bot_chat, "/rules add ночь чат=@anna часы=22:00-08:00 дни=пн-пт пауза=1ч приоритет=3 "
                  "| цена, прайс | {name}, отвечу утром")
    rule_id = (await pool.fetchrow("SELECT * FROM auto_rules"))["id"]
    assert f"Правило #{rule_id} «ночь» добавлено" in added and "Анна Петрова" in added

    saved = await pool.fetchrow("SELECT * FROM auto_rules")
    assert (saved["owner_id"], saved["chat_id"], saved["match_type"], saved["pattern"]) == (
        OWNER_ID, PEER_ID, "keywords", "цена, прайс")
    assert (saved["active_from"], saved["active_to"], saved["weekdays"]) == (
        time(22), time(8), [1, 2, 3, 4, 5])
    assert (saved["cooldown_seconds"], saved["priority"], saved["is_enabled"]) == (3600, 3, True)

    listing = await rules_command(bot_chat, "/rules")
    assert f"#{rule_id} [вкл] ночь · приоритет 3" in listing
    assert "Анна Петрова · 22:00–08:00 · пн, вт, ср, чт, пт · пауза 1 ч" in listing

    assert "выключено" in await rules_command(bot_chat, f"/rules off {rule_id}")
    assert (await pool.fetchrow("SELECT * FROM auto_rules"))["is_enabled"] is False
    assert "[ВЫКЛ]" in await rules_command(bot_chat, "/rules")
    assert "включено" in await rules_command(bot_chat, f"/rules on #{rule_id}")
    assert "удалено" in await rules_command(bot_chat, f"/rules del {rule_id}")
    assert f"Правила #{rule_id} нет" in await rules_command(bot_chat, f"/rules del {rule_id}")
    assert await pool.fetchval("SELECT count(*) FROM auto_rules") == 0


async def test_rules_errors_and_help(bot_chat, pool):
    assert "три части" in await rules_command(bot_chat, "/rules add ночь | цена")
    assert "не нашёлся" in await rules_command(bot_chat, "/rules add ночь чат=бегемот | цена | ответ")
    assert "Ошибка в регулярном выражении" in await rules_command(
        bot_chat, "/rules add ночь | re:(( | ответ")
    assert "Нужен номер правила" in await rules_command(bot_chat, "/rules off ночь")
    assert "Не понял" in await rules_command(bot_chat, "/rules включи")
    assert "/rules add <имя>" in await rules_command(bot_chat, "/rules help")
    assert await pool.fetchval("SELECT count(*) FROM auto_rules") == 0


async def test_rules_are_private_to_owner(bot_chat, pool):
    stranger = user_dict(3003, "Чужой")
    rule_id = await add_rule(pool)
    assert await rules_command(bot_chat, "/rules", stranger) is None            # не владелец
    assert await rules_command(bot_chat, "/rules add x | цена | спам", PEER) is None

    await owner.remember_connection(
        connection_update(connection_id="conn-2", user=stranger).business_connection, pool)
    assert "Правил автоответа пока нет" in await rules_command(bot_chat, "/rules", stranger)
    assert f"Правила #{rule_id} нет" in await rules_command(bot_chat, f"/rules del {rule_id}", stranger)
    assert f"Правила #{rule_id} нет" in await rules_command(bot_chat, f"/rules off {rule_id}", stranger)
    assert "не нашёлся" in await rules_command(
        bot_chat, "/rules add x чат=@anna | цена | спам", stranger)             # чужой чат не виден
    assert (await pool.fetchrow("SELECT * FROM auto_rules"))["is_enabled"] is True


async def test_default_cooldown_in_schema_is_six_hours(pool):
    rule_id = await pool.fetchval(
        "INSERT INTO auto_rules (name, pattern, reply_text) VALUES ('из базы', 'цена', 'ответ') RETURNING id")
    assert await pool.fetchval("SELECT cooldown_seconds FROM auto_rules WHERE id = $1", rule_id) == 21600
    context = make_context(pool)
    await incoming(context)                    # общее правило (owner_id NULL) действует
    assert context.bot.texts(PEER_ID) == ["ответ"]
