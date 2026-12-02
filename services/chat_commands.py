"""Разбор команд владельца: команды в переписке (`.export 7d`), метка `!!`, периоды и форматы.

Чистые функции без сети и базы. Ошибка в аргументах — CommandError с текстом для владельца.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

FORMATS = ("md", "json", "txt")
MAX_DAYS = 3650
MAX_COUNT = 100_000


class CommandError(ValueError):
    """Команда набрана неверно. Текст исключения показываем владельцу как есть."""


@dataclass(frozen=True)
class Period:
    """Период выгрузки: последние N дней/часов, последние N сообщений или вся переписка."""

    kind: str  # days | hours | count | all
    value: int = 0

    def since(self, now: datetime) -> datetime | None:
        if self.kind == "days":
            return now - timedelta(days=self.value)
        if self.kind == "hours":
            return now - timedelta(hours=self.value)
        return None

    @property
    def limit(self) -> int | None:
        return self.value if self.kind == "count" else None

    @property
    def label(self) -> str:
        """Коротко, для имени файла: 7d, 24h, 100, all."""
        suffix = {"days": "d", "hours": "h", "count": "", "all": ""}[self.kind]
        return "all" if self.kind == "all" else f"{self.value}{suffix}"

    @property
    def title(self) -> str:
        """По-русски, для подписи: «за 7 дн.», «последние 100 сообщений»."""
        if self.kind == "days":
            return f"за {self.value} дн."
        if self.kind == "hours":
            return f"за {self.value} ч"
        if self.kind == "count":
            return f"последние {self.value} сообщ."
        return "вся переписка"


DEFAULT_EXPORT_PERIOD = Period("days", 30)
DEFAULT_SUM_PERIOD = Period("days", 7)

_PERIOD_RE = re.compile(r"^(\d{1,6})([dhдч]?)$")


def parse_period(token: str) -> Period | None:
    """`7d`, `24h`, `100`, `all` (а также `7д`, `24ч`, `все`). Не период — None."""
    token = token.strip().strip("[]<>").lower()  # `.sum [7d]` из справки — тоже годится
    if token in ("all", "все", "всё"):
        return Period("all")
    m = _PERIOD_RE.match(token)
    if not m:
        return None
    value, unit = int(m.group(1)), m.group(2)
    if value <= 0:
        return None
    if unit in ("d", "д"):
        return Period("days", value) if value <= MAX_DAYS else None
    if unit in ("h", "ч"):
        return Period("hours", value) if value <= MAX_DAYS * 24 else None
    return Period("count", value) if value <= MAX_COUNT else None


def parse_export_args(arg: str) -> tuple[Period, str]:
    """Аргументы `.export`: период и формат в любом порядке, оба необязательны."""
    period: Period | None = None
    fmt: str | None = None
    for token in arg.split():
        low = token.strip("[]<>").lower()
        if low in FORMATS and fmt is None:
            fmt = low
            continue
        parsed = parse_period(low)
        if parsed is not None and period is None:
            period = parsed
            continue
        raise CommandError(
            f"Не понял «{token}». Формат: .export [7d|30d|100|all] [md|json|txt]"
        )
    return period or DEFAULT_EXPORT_PERIOD, fmt or "md"


def parse_sum_args(arg: str) -> Period:
    """Аргумент `.sum`: необязательный период (по умолчанию 7 дней)."""
    tokens = arg.split()
    if not tokens:
        return DEFAULT_SUM_PERIOD
    period = parse_period(tokens[0]) if len(tokens) == 1 else None
    if period is None:
        raise CommandError(f"Не понял «{arg.strip()}». Формат: .sum [7d|24h|100|all]")
    return period


_SWITCH = {
    "on": True, "вкл": True, "да": True, "1": True,
    "off": False, "выкл": False, "нет": False, "0": False,
    "auto": None, "авто": None, "default": None,
}


def parse_switch(arg: str, *, allow_auto: bool = False) -> bool | None | str:
    """`on`/`off` (и `auto`, если разрешено) → True/False/None; пусто → "status"."""
    token = arg.strip().lower()
    if not token:
        return "status"
    if token in _SWITCH and (allow_auto or _SWITCH[token] is not None):
        return _SWITCH[token]
    raise CommandError("Нужно on или off" + (" (или auto — как в общей настройке)" if allow_auto else ""))


@dataclass(frozen=True)
class ChatCommand:
    name: str      # export | fix | t | sum | voice | help
    arg: str = ""  # всё, что после имени команды


_ALIASES = {
    "export": "export", "экспорт": "export",
    "fix": "fix", "фикс": "fix",
    "t": "t", "ш": "t",
    "sum": "sum", "итог": "sum",
    "voice": "voice", "голос": "voice",
    "help": "help", "помощь": "help",
}
COMMAND_NAMES = tuple(sorted(set(_ALIASES.values())))

_COMMAND_RE = re.compile(r"^\.([a-zа-яё]+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


def parse_chat_command(text: str | None) -> ChatCommand | None:
    """Команда в переписке: точка, имя, аргументы. Всё прочее (в том числе `.env`, `...`) — None."""
    if not text:
        return None
    m = _COMMAND_RE.match(text.strip())
    if not m:
        return None
    name = _ALIASES.get(m.group(1).lower())
    if name is None:
        return None
    return ChatCommand(name, (m.group(2) or "").strip())


_FIX_MARKER_RE = re.compile(r"^(.*\S)\s+!!\s*$", re.DOTALL)


def split_fix_marker(text: str | None) -> str | None:
    """Текст без метки `!!`, если сообщение ею кончается; иначе None.

    Метка — отдельные `!!` после пробела или с новой строки: «Ура!!» меткой не считается.
    """
    if not text:
        return None
    m = _FIX_MARKER_RE.match(text)
    if not m or m.group(1).endswith("!"):
        return None
    return m.group(1)
