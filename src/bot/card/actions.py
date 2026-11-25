"""Конечный автомат карточки черновика заказа. ``apply`` и ``apply_text`` чистые: возвращают
изменённую копию сессии, ничего не записывая.

«Сохранить» и «Отмена» возвращаются вызывающему как намерения: запись выполняет только
``OrderCommitService`` после явного подтверждения. Готовность черновика вычисляет Python
(``draft_ready``), кнопке не доверяем — сервис перепроверяет её сам. Все значения вводятся
простыми полями и нормализуются функциями ``src/domain/orders.py``; непонятный ввод оставляет
поле прежним и показывает подсказку, а не догадку.
"""

from collections.abc import Callable
from dataclasses import dataclass

from src.bot.card.codec import Action
from src.domain.orders import (
    draft_ready,
    missing_fields,
    normalize_name,
    normalize_phone,
    normalize_quantity,
    parse_size_pair,
)
from src.models import ChatSession, OrderDraft, OrderItem, UiState

MAX_TYPE_LEN = 60
MAX_EMAIL_LEN = 60
MAX_ITEMS = 20  # больше изделий в одном заказе не добавляем кнопкой; текстом — без ограничений


@dataclass(frozen=True)
class CommitIntent:
    draft_id: str
    version: int


@dataclass(frozen=True)
class CancelIntent:
    draft_id: str


@dataclass(frozen=True)
class RetryIntent:
    kind: str  # "engine" | "orders"


@dataclass
class ApplyResult:
    session: ChatSession
    stale: bool = False  # нажатие относится к старой карточке: ничего не изменилось, перерисовать
    intent: CommitIntent | CancelIntent | RetryIntent | None = None
    notice: str | None = None  # короткое сообщение для клиента
    unparsed_text: str | None = None  # текст уходит движку как обычное сообщение


@dataclass
class _Out:
    intent: object | None = None
    notice: str | None = None
    bump: bool = True


def _item(draft: OrderDraft, number: int | None) -> OrderItem | None:
    if number is None or not 1 <= number <= len(draft.items):
        return None
    return draft.items[number - 1]


def _next_item_id(draft: OrderDraft) -> str:
    numbers = [int(it.item_id[1:]) for it in draft.items if it.item_id.startswith("i") and it.item_id[1:].isdigit()]
    return f"i{max(numbers, default=0) + 1}"


def _reset_ui(s: ChatSession, view: str = "card", line_id: int | None = None) -> None:
    s.ui = UiState(view=view, line_id=line_id)


# --- handlers -------------------------------------------------------------------------------------


def _h_ok(s, a):
    if not draft_ready(s.order_draft):
        missing = ", ".join(missing_fields(s.order_draft))
        return _Out(notice=f"Заказ пока неполный. Не хватает: {missing}.", bump=False)
    return _Out(intent=CommitIntent(s.order_draft.draft_id, s.order_draft.version), bump=False)


def _h_cancel(s, a):
    return _Out(intent=CancelIntent(s.order_draft.draft_id), bump=False)


def _h_back(s, a):
    _reset_ui(s)
    return _Out(bump=False)


def _h_add(s, a):
    draft = s.order_draft
    if len(draft.items) >= MAX_ITEMS:
        return _Out(
            notice=f"В одном заказе не больше {MAX_ITEMS} изделий. Лишнее оформите следующим заказом.", bump=False
        )
    draft.items.append(OrderItem(item_id=_next_item_id(draft)))
    s.ui = UiState(view="item_edit", line_id=len(draft.items))
    return _Out()


def _h_edit(s, a):
    number = a.int_arg()
    if _item(s.order_draft, number) is None:
        return _Out(bump=False)
    s.ui = UiState(view="item_edit", line_id=number)
    return _Out(bump=False)


def _h_del(s, a):
    number = a.int_arg()
    if _item(s.order_draft, number) is None:
        return _Out(bump=False)
    s.order_draft.items.pop(number - 1)
    _reset_ui(s)
    return _Out()


def _h_contact(s, a):
    s.ui = UiState(view="contact_edit")
    return _Out(bump=False)


def _h_field(s, a):
    """Кнопки полей: запоминают, какое поле ждёт ввода текстом."""
    wait = {
        "ftype": "item_type",
        "fsize": "item_size",
        "fqty": "item_qty",
        "cname": "contact_name",
        "cphone": "contact_phone",
        "cemail": "contact_email",
    }[a.name]
    if wait.startswith("item_") and _item(s.order_draft, s.ui.line_id) is None:
        return _Out(bump=False)
    s.ui.awaiting_input = wait
    return _Out(bump=False)


def _h_retry(s, a):
    return _Out(intent=RetryIntent(a.arg or ""), bump=False)


_HANDLERS: dict[str, Callable] = {
    "ok": _h_ok,
    "cancel": _h_cancel,
    "back": _h_back,
    "add": _h_add,
    "edit": _h_edit,
    "del": _h_del,
    "contact": _h_contact,
    "ftype": _h_field,
    "fsize": _h_field,
    "fqty": _h_field,
    "cname": _h_field,
    "cphone": _h_field,
    "cemail": _h_field,
    "retry": _h_retry,
}


def apply(session: ChatSession, action: Action) -> ApplyResult:
    """Применяет одно нажатие кнопки. Устаревшее нажатие (другой черновик или версия) возвращает
    сессию без изменений и ``stale=True``."""
    s = session.model_copy(deep=True)
    if action.draft_id is not None and (
        s.order_draft is None
        or s.order_draft.draft_id != action.draft_id
        or s.order_draft.version != action.version
    ):
        return ApplyResult(session, stale=True)
    handler = _HANDLERS.get(action.name)
    if handler is None:
        return ApplyResult(session, stale=True)
    if action.name != "retry" and s.order_draft is None:
        return ApplyResult(session, stale=True)
    out = handler(s, action)
    if out.bump and s.order_draft is not None:
        s.order_draft.version += 1
    return ApplyResult(s, intent=out.intent, notice=out.notice)


# --- текстовый ввод полей ---------------------------------------------------------------------------

SIZE_HINT = "Не понял размер. Напишите, например: 1000х1200 мм."
QTY_HINT = "Не понял количество. Напишите целое число, например: 2."


def _set_item_field(s: ChatSession, text: str) -> str | None:
    """Применяет ввод к текущему изделию; возвращает подсказку при ошибке или ``None``."""
    item = _item(s.order_draft, s.ui.line_id)
    if item is None:
        _reset_ui(s)
        return None
    wait = s.ui.awaiting_input
    try:
        if wait == "item_type":
            value = " ".join(text.split())[:MAX_TYPE_LEN]
            if not value:
                return "Напишите тип изделия, например: окно или дверь балконная."
            item.product_type = value
        elif wait == "item_size":
            if text.lstrip().startswith("-"):
                return SIZE_HINT
            width, height = parse_size_pair(text)
            if width is None:
                return SIZE_HINT
            item.width_mm, item.height_mm = width, height
        elif wait == "item_qty":
            item.quantity = normalize_quantity(text)
    except ValueError as exc:
        return str(exc)
    return None


def _set_contact_field(s: ChatSession, text: str) -> str | None:
    contact = s.order_draft.contact
    wait = s.ui.awaiting_input
    if wait == "contact_name":
        name = normalize_name(text)
        if name is None:
            return "Напишите имя, например: Иван."
        contact.name = name
    elif wait == "contact_phone":
        phone = normalize_phone(text)
        if phone is None or len([c for c in phone if c.isdigit()]) < 7:
            return "Не понял номер. Напишите, например: +375 29 000-00-21."
        contact.phone = phone
    elif wait == "contact_email":
        email = " ".join(text.split())[:MAX_EMAIL_LEN]
        if "@" not in email:
            return "Напишите почту, например: ivan@example.com. Почта необязательна."
        contact.email = email
    return None


def apply_text(session: ChatSession, text: str) -> ApplyResult:
    """Обрабатывает текстовое сообщение, пока карточка ждёт ввода поля.

    Без ожидания ввода текст уходит движку (``unparsed_text``). Непонятное значение поля не
    меняет черновик: клиент получает подсказку с примером и может повторить или нажать «Назад».
    """
    s = session.model_copy(deep=True)
    wait = s.ui.awaiting_input
    text = text.strip()
    if wait is None or s.order_draft is None:
        s.ui.awaiting_input = None
        return ApplyResult(s, unparsed_text=text)
    notice = (
        _set_item_field(s, text) if wait.startswith("item_") else _set_contact_field(s, text)
    )
    if notice is not None:
        return ApplyResult(s, notice=notice)
    s.ui.awaiting_input = None
    s.order_draft.version += 1
    return ApplyResult(s)
