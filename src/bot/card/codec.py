"""Кодек callback data карточки заказа. Telegram разрешает 64 байта на кнопку, поэтому каждый
аргумент — номер изделия или короткий токен.

Форматы: ``c1:<draft_id>:<version>:<action>[:<arg>]`` (кнопки черновика; id и версия нужны для
проверки устаревания), ``r1:<kind>`` (кнопки без черновика: повтор хода, список заказов),
``o1:<order_id>`` (деталь заказа), ``o2:<order_id>`` (дозаказ новым черновиком).
"""

import re
from dataclasses import dataclass

MAX_BYTES = 64

DRAFT_ACTIONS = frozenset(
    {
        "ok",  # сохранить заказ
        "cancel",  # отменить черновик
        "add",  # добавить изделие
        "edit",  # открыть изделие (arg — номер с 1)
        "del",  # удалить изделие (arg — номер с 1)
        "contact",  # открыть контакты
        "back",  # назад к карточке
        "ftype",  # ввод типа изделия
        "fsize",  # ввод размеров изделия
        "fqty",  # ввод количества
        "cname",  # ввод имени
        "cphone",  # ввод телефона
        "cemail",  # ввод почты
    }
)
RETRY_KINDS = frozenset({"engine", "orders"})

_ARG = re.compile(r"^-?\d+(:\d+)?$")
_TOKEN = re.compile(r"^[0-9a-z]{1,16}$")
_ORDER_ID = re.compile(r"^[0-9A-Za-z-]{1,24}$")


class CallbackError(ValueError):
    """Callback data испорчены, чужие или слишком длинные."""


@dataclass(frozen=True)
class Action:
    name: str
    arg: str | None = None
    draft_id: str | None = None  # задаётся для кнопок c1: по нему проверяется устаревание
    version: int | None = None

    def int_arg(self) -> int:
        if self.arg is None:
            raise CallbackError("the action needs a number")
        try:
            return int(self.arg)
        except ValueError as exc:
            raise CallbackError("the action argument is not a number") from exc


def _checked(data: str) -> str:
    if len(data.encode("utf-8")) > MAX_BYTES:
        raise CallbackError("callback data is longer than 64 bytes")
    return data


def encode_card(draft_id: str, version: int, name: str, arg: int | str | None = None) -> str:
    if name not in DRAFT_ACTIONS:
        raise CallbackError(f"unknown action {name!r}")
    if not _TOKEN.match(draft_id):
        raise CallbackError("bad draft id")
    data = f"c1:{draft_id}:{version}:{name}"
    if arg is not None:
        if not _ARG.match(str(arg)):
            raise CallbackError("bad argument")
        data += f":{arg}"
    return _checked(data)


def encode_retry(kind: str) -> str:
    if kind not in RETRY_KINDS:
        raise CallbackError(f"unknown kind {kind!r}")
    return _checked(f"r1:{kind}")


def encode_order(order_id: str) -> str:
    """Кнопка детали заказа: ``o1:<order_id>``."""
    if not _ORDER_ID.match(order_id):
        raise CallbackError("bad order id")
    return _checked(f"o1:{order_id}")


def encode_reorder(order_id: str) -> str:
    """Кнопка дозаказа (новый черновик по мотивам заказа): ``o2:<order_id>``."""
    if not _ORDER_ID.match(order_id):
        raise CallbackError("bad order id")
    return _checked(f"o2:{order_id}")


def decode(data: str) -> Action:
    """Разбирает callback data в :class:`Action`; на всё остальное поднимает :class:`CallbackError`."""
    _checked(data)
    parts = data.split(":", 4)
    if parts[0] == "c1" and len(parts) >= 4:
        _, draft_id, version, name = parts[:4]
        arg = parts[4] if len(parts) == 5 else None
        if name not in DRAFT_ACTIONS or not _TOKEN.match(draft_id) or not version.isdigit():
            raise CallbackError("bad draft callback")
        if arg is not None and not _ARG.match(arg):
            raise CallbackError("bad argument")
        return Action(name, arg, draft_id=draft_id, version=int(version))
    if parts[0] == "r1" and len(parts) == 2 and parts[1] in RETRY_KINDS:
        return Action("retry", parts[1])
    if parts[0] in ("o1", "o2") and len(parts) == 2 and _ORDER_ID.match(parts[1]):
        return Action("order" if parts[0] == "o1" else "reorder", parts[1])
    raise CallbackError("unknown callback")
