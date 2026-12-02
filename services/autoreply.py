"""Автоответы: проверка условий правила и разбор `/rules add`. Чистые функции без сети и базы.

Правило — строка таблицы auto_rules: условие по тексту (ключевые слова или регулярное
выражение), чат (или все), часы и дни недели в часовом поясе правила (Москва), текст ответа
с подстановкой {name}, пауза между срабатываниями в одном чате.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, time
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import regex

from services.chat_commands import CommandError
from services.export import MSK

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN = 6 * 3600
MAX_COOLDOWN = 30 * 24 * 3600
# Защита от «тяжёлых» регулярных выражений: короткий шаблон, короткий текст, предел по времени.
MAX_REGEX_LENGTH = 200
MAX_KEYWORDS_LENGTH = 500
MAX_MATCH_TEXT = 2000
REGEX_TIMEOUT = 0.2  # секунд
MAX_NAME_LENGTH = 32
MAX_REPLY_LENGTH = 4096

_DAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_DAY_ALIASES = {**{d: i + 1 for i, d in enumerate(_DAYS)},
                **{d: i + 1 for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))},
                **{str(i): i for i in range(1, 8)}}

RULES_HELP = """\
Автоответы — бот сам отвечает на входящие по условию. Формат:
/rules add <имя> [опции] | <условие> | <текст ответа>

Условие: слова или фразы через запятую (хватит любого, регистр не важен, совпадает и часть \
слова: «цен» поймает «цена» и «цены») либо re:<регулярное выражение>.
В тексте ответа {name} — имя собеседника.
Опции (через пробел, все необязательны):
  чат=@username | id | имя — только эта переписка (иначе все)
  часы=20:00-09:00 — в какое время (по Москве)
  дни=пн-пт или дни=сб,вс
  пауза=6ч — не чаще раза в это время в одной переписке (30м, 6ч, 1д; по умолчанию 6ч)
  приоритет=10 — из подходящих срабатывает правило с большим приоритетом

Пример:
/rules add ночь часы=22:00-08:00 | цена, сколько стоит | {name}, здравствуйте! Отвечу утром.

/rules — список; /rules on <id>, /rules off <id>, /rules del <id>
На одно сообщение отвечает одно правило. Ботам и на мои сообщения бот не отвечает."""


# --- Проверка условий -----------------------------------------------------------

def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def keyword_list(pattern: str) -> list[str]:
    return [k for k in (_norm(part).strip() for part in pattern.split(",")) if k]


def text_matches(rule: Mapping, text: str) -> bool:
    """Текст сообщения подходит под условие правила?"""
    text = (text or "")[:MAX_MATCH_TEXT]
    if not text:
        return False
    if rule["match_type"] == "regex":
        pattern = rule["pattern"]
        if len(pattern) > MAX_REGEX_LENGTH:
            return False
        try:
            return regex.search(pattern, text, flags=regex.IGNORECASE,
                                timeout=REGEX_TIMEOUT) is not None
        except TimeoutError:
            logger.warning("Автоответ: выражение правила %s не уложилось в %s с — пропущено",
                           rule.get("id"), REGEX_TIMEOUT)
            return False
        except regex.error as e:
            logger.warning("Автоответ: неверное выражение в правиле %s: %s", rule.get("id"), e)
            return False
    normalized = _norm(text)
    return any(keyword in normalized for keyword in keyword_list(rule["pattern"]))


def _zone(name: str | None):
    try:
        return ZoneInfo(name) if name else MSK
    except (ZoneInfoNotFoundError, ValueError):
        return MSK  # в образе может не быть базы часовых поясов; Москва — постоянные +3


def is_active_at(rule: Mapping, now: datetime) -> bool:
    """Правило действует в этот момент: день недели и часы — по часовому поясу правила."""
    local = now.astimezone(_zone(rule.get("timezone")))
    weekdays = rule.get("weekdays")
    if weekdays and local.isoweekday() not in weekdays:
        return False
    start, end = rule.get("active_from"), rule.get("active_to")
    if start is None or end is None or start == end:
        return True
    current = local.time().replace(tzinfo=None)
    if start < end:
        return start <= current < end
    return current >= start or current < end  # через полночь


def pick_rule(rules: Sequence[Mapping], chat_id: int, text: str, now: datetime) -> Mapping | None:
    """Первое подходящее правило. rules — уже в порядке приоритета."""
    for rule in rules:
        if not rule.get("is_enabled", True):
            continue
        if rule.get("chat_id") is not None and rule["chat_id"] != chat_id:
            continue
        if is_active_at(rule, now) and text_matches(rule, text):
            return rule
    return None


def render_reply(rule: Mapping, name: str | None) -> str:
    """Текст ответа с подстановкой {name}. Пусто — отвечать нечем."""
    text = rule.get("reply_text") or rule.get("template_text") or ""
    return text.replace("{name}", name or "").strip()[:MAX_REPLY_LENGTH]


# --- Разбор `/rules add` ----------------------------------------------------------

@dataclass(frozen=True)
class RuleSpec:
    name: str
    match_type: str
    pattern: str
    reply_text: str
    chat_query: str | None = None
    active_from: time | None = None
    active_to: time | None = None
    weekdays: tuple[int, ...] | None = None
    cooldown_seconds: int = DEFAULT_COOLDOWN
    priority: int = 0


def _parse_time(token: str) -> time:
    hours, _, minutes = token.partition(":")
    if not hours.isdigit() or (minutes and not minutes.isdigit()):
        raise ValueError(token)
    return time(int(hours) % 24 if int(hours) == 24 else int(hours), int(minutes or 0))


def parse_hours(value: str) -> tuple[time, time]:
    try:
        start, end = value.split("-")
        return _parse_time(start), _parse_time(end)
    except ValueError:
        raise CommandError(f"Не понял часы «{value}». Пример: часы=20:00-09:00") from None


def parse_days(value: str) -> tuple[int, ...]:
    days: set[int] = set()
    try:
        for part in value.lower().split(","):
            first, sep, last = part.partition("-")
            start = _DAY_ALIASES[first.strip()]
            end = _DAY_ALIASES[last.strip()] if sep else start
            day = start
            while True:
                days.add(day)
                if day == end:
                    break
                day = day % 7 + 1
    except KeyError:
        raise CommandError(f"Не понял дни «{value}». Пример: дни=пн-пт или дни=сб,вс") from None
    return tuple(sorted(days))


_UNITS = {"с": 1, "s": 1, "м": 60, "m": 60, "ч": 3600, "h": 3600, "д": 86400, "d": 86400}


def parse_pause(value: str) -> int:
    value = value.lower()
    if value == "0":
        return 0
    if len(value) > 1 and value[:-1].isdigit() and value[-1] in _UNITS:
        seconds = int(value[:-1]) * _UNITS[value[-1]]
        if seconds <= MAX_COOLDOWN:
            return seconds
    raise CommandError(f"Не понял паузу «{value}». Примеры: пауза=30м, пауза=6ч, пауза=1д (до 30д)")


_OPTION_NAMES = {
    "чат": "chat", "chat": "chat", "часы": "hours", "hours": "hours", "дни": "days",
    "days": "days", "пауза": "pause", "pause": "pause", "приоритет": "priority",
    "priority": "priority",
}


def parse_rule_spec(arg: str) -> RuleSpec:
    """`<имя> [опции] | <условие> | <текст ответа>` → RuleSpec. Ошибка — CommandError."""
    parts = arg.split("|", 2)
    if len(parts) < 3:
        raise CommandError("Нужны три части через «|»: имя и опции | условие | текст ответа.\n\n"
                           + RULES_HELP)
    head, condition, reply = (p.strip() for p in parts)
    tokens = head.split()
    if not tokens or "=" in tokens[0]:
        raise CommandError("Первым идёт имя правила (одно слово), потом опции.")
    name = tokens[0]
    if len(name) > MAX_NAME_LENGTH:
        raise CommandError(f"Имя правила длиннее {MAX_NAME_LENGTH} символов.")

    options: dict = {}
    for token in tokens[1:]:
        key, sep, value = token.partition("=")
        option = _OPTION_NAMES.get(key.lower())
        if not sep or not value or option is None:
            raise CommandError(f"Не понял опцию «{token}». Есть: чат=, часы=, дни=, пауза=, приоритет=")
        if option == "chat":
            options["chat_query"] = value
        elif option == "hours":
            options["active_from"], options["active_to"] = parse_hours(value)
        elif option == "days":
            options["weekdays"] = parse_days(value)
        elif option == "pause":
            options["cooldown_seconds"] = parse_pause(value)
        else:
            if not value.lstrip("-").isdigit() or abs(int(value)) > 1000:
                raise CommandError("Приоритет — целое число от -1000 до 1000.")
            options["priority"] = int(value)

    if condition.lower().startswith("re:"):
        match_type, pattern = "regex", condition[3:].strip()
        if not pattern:
            raise CommandError("После re: нужно регулярное выражение.")
        if len(pattern) > MAX_REGEX_LENGTH:
            raise CommandError(f"Регулярное выражение длиннее {MAX_REGEX_LENGTH} символов.")
        try:
            regex.compile(pattern, regex.IGNORECASE)
        except regex.error as e:
            raise CommandError(f"Ошибка в регулярном выражении: {e}") from None
    else:
        match_type, pattern = "keywords", ", ".join(keyword_list(condition))
        if not pattern:
            raise CommandError("Нужно условие: слова через запятую или re:<выражение>.")
        if len(pattern) > MAX_KEYWORDS_LENGTH:
            raise CommandError(f"Список слов длиннее {MAX_KEYWORDS_LENGTH} символов.")

    if not reply:
        raise CommandError("Нужен текст ответа (третья часть после «|»).")
    if len(reply) > MAX_REPLY_LENGTH:
        raise CommandError("Текст ответа длиннее 4096 символов — в одно сообщение не влезет.")
    return RuleSpec(name=name, match_type=match_type, pattern=pattern, reply_text=reply, **options)


# --- Описание правила для `/rules` ------------------------------------------------

def format_pause(seconds: int) -> str:
    if seconds == 0:
        return "без паузы"
    for unit, size in (("д", 86400), ("ч", 3600), ("мин", 60)):
        if seconds % size == 0:
            return f"{seconds // size} {unit}"
    return f"{seconds} с"


def format_days(weekdays: Sequence[int] | None) -> str:
    if not weekdays or len(set(weekdays)) == 7:
        return "все дни"
    return ", ".join(_DAYS[d - 1] for d in sorted(set(weekdays)))


def describe_rule(rule: Mapping, chat_name: str | None = None) -> str:
    state = "вкл" if rule["is_enabled"] else "ВЫКЛ"
    condition = ("выражение: " if rule["match_type"] == "regex" else "слова: ") + rule["pattern"]
    where = "все чаты" if rule.get("chat_id") is None else (chat_name or f"чат {rule['chat_id']}")
    start, end = rule.get("active_from"), rule.get("active_to")
    hours = f"{start:%H:%M}–{end:%H:%M}" if start is not None and end is not None and start != end \
        else "круглосуточно"
    reply = rule.get("reply_text") or rule.get("template_text") or "(нет текста)"
    if len(reply) > 200:
        reply = reply[:200] + "…"
    return (f"#{rule['id']} [{state}] {rule['name']} · приоритет {rule['priority']}\n"
            f"  {condition}\n"
            f"  {where} · {hours} · {format_days(rule.get('weekdays'))} · "
            f"пауза {format_pause(rule['cooldown_seconds'])}\n"
            f"  ответ: {reply}")
