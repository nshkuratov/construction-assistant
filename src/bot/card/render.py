"""Рендерит сессию в карточку черновика заказа: текст и кнопки. Чистая функция; текст в HTML.

Карточка показывает каждое изделие с номером (тип, размеры, количество — или что именно не
указано), контакты и список недостающих обязательных данных. Недостающие поля вычисляет Python
(``missing_fields``), а не модель. Кнопка «Сохранить заказ» появляется только при выполнении
доменных условий; сервис записи перепроверяет их сам. Пользовательский текст экранируется,
длинные значения сокращаются, чтобы не ломать лимиты Telegram.
"""

import html
from dataclasses import dataclass, field

from src.bot.card.codec import encode_card
from src.domain.orders import draft_ready, missing_fields
from src.models import ChatSession, CustomerContact, OrderItem

_NAME_LEN = 48
_MAX_ITEMS_SHOWN = 20
_MAX_TEXT_CHARS = 4000  # лимит Telegram — 4096; держим запас


@dataclass(frozen=True)
class Button:
    label: str
    data: str | None = None  # callback data
    url: str | None = None


@dataclass
class CardView:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    parse_mode: str = "HTML"


def short_name(name: str, limit: int = _NAME_LEN) -> str:
    """Начало и конец вокруг «…», чтобы длинное значение не ломало карточку."""
    name = " ".join(name.split())
    if len(name) <= limit:
        return name
    tail_len = max((limit - 1) // 2, 1)
    tail = name[-tail_len:]
    if " " in tail and name[-tail_len - 1] != " ":
        tail = tail.split(" ", 1)[1]
    head = name[: limit - 1 - len(tail)].rstrip()
    return f"{head}…{tail}"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _item_line(number: int, item: OrderItem) -> str:
    product = short_name(item.product_type, _NAME_LEN) if item.product_type else "тип не указан"
    if item.width_mm is not None and item.height_mm is not None:
        size = f"{item.width_mm} × {item.height_mm} мм"
    elif item.width_mm is not None:
        size = f"ширина {item.width_mm} мм, высота не указана"
    elif item.height_mm is not None:
        size = f"высота {item.height_mm} мм, ширина не указана"
    else:
        size = "размер не указан"
    quantity = f"{item.quantity} шт." if item.quantity is not None else "количество не указано"
    return f"{number}. {_esc(product)} — {_esc(size)} — {_esc(quantity)}"


def _contact_lines(contact: CustomerContact) -> list[str]:
    name = _esc(short_name(contact.name, _NAME_LEN)) if contact.name else "не указано"
    phone = _esc(contact.phone) if contact.phone else "не указан"
    email = _esc(short_name(contact.email, _NAME_LEN)) if contact.email else "не указана (необязательно)"
    return [f"👤 {name} · {phone}", f"✉️ {email}"]


class _Buttons:
    """Кнопки черновика несут id и версию черновика для проверки устаревания."""

    def __init__(self, session: ChatSession):
        self.draft = session.order_draft

    def c(self, label: str, name: str, arg: int | str | None = None) -> Button:
        return Button(label, encode_card(self.draft.draft_id, self.draft.version, name, arg))


def _view_card(session: ChatSession) -> CardView:
    draft = session.order_draft
    b = _Buttons(session)
    lines = ["🪟 <b>Черновик заказа</b>", ""]
    rows: list[list[Button]] = []
    if not draft.items:
        lines.append("Пока нет изделий. Напишите заявку текстом или нажмите «➕ Изделие».")
    else:
        shown = draft.items[:_MAX_ITEMS_SHOWN]
        lines += [_item_line(n, item) for n, item in enumerate(shown, start=1)]
        if len(draft.items) > len(shown):
            lines.append(f"… и ещё {len(draft.items) - len(shown)} — ими можно управлять текстом.")
        pair: list[Button] = []
        for n in range(1, len(shown) + 1):
            pair += [b.c(f"✏️ {n}", "edit", n), b.c(f"🗑 {n}", "del", n)]
            if len(pair) >= 4:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
    lines += ["", *_contact_lines(draft.contact), ""]
    if draft_ready(draft):
        lines.append("Всё заполнено. Проверьте и нажмите «Сохранить заказ».")
    else:
        lines.append("Не хватает: " + _esc(", ".join(missing_fields(draft))))
    rows.append([b.c("➕ Изделие", "add"), b.c("👤 Контакты", "contact")])
    last = [b.c("✖️ Отмена", "cancel")]
    if draft_ready(draft):
        last.insert(0, b.c("✅ Сохранить заказ", "ok"))
    rows.append(last)
    return CardView(_clip("\n".join(lines)), rows)


_FIELD_HINTS = {
    "item_type": "Напишите тип изделия, например: окно или дверь балконная.",
    "item_size": "Напишите размеры, например: 1000х1200 мм.",
    "item_qty": "Напишите количество, целое число, например: 2.",
    "contact_name": "Напишите имя, например: Иван.",
    "contact_phone": "Напишите телефон, например: +375 29 000-00-21.",
    "contact_email": "Напишите почту, например: ivan@example.com. Почта необязательна.",
}


def _view_item_edit(session: ChatSession) -> CardView:
    draft = session.order_draft
    number = session.ui.line_id
    item = draft.items[number - 1] if number and 1 <= number <= len(draft.items) else None
    if item is None:
        return _view_card(session)
    b = _Buttons(session)
    lines = ["🪟 <b>Черновик заказа</b>", "", f"✏️ Изделие {number}:", _item_line(number, item), ""]
    if session.ui.awaiting_input in _FIELD_HINTS:
        lines.append(_FIELD_HINTS[session.ui.awaiting_input])
    rows = [
        [b.c("🏷 Тип", "ftype"), b.c("📐 Размеры", "fsize"), b.c("🔢 Количество", "fqty")],
        [b.c("⬅️ Назад", "back")],
    ]
    return CardView(_clip("\n".join(lines)), rows)


def _view_contact_edit(session: ChatSession) -> CardView:
    b = _Buttons(session)
    lines = ["🪟 <b>Черновик заказа</b>", "", "👤 Контакты:", *_contact_lines(session.order_draft.contact), ""]
    if session.ui.awaiting_input in _FIELD_HINTS:
        lines.append(_FIELD_HINTS[session.ui.awaiting_input])
    rows = [
        [b.c("Имя", "cname"), b.c("Телефон", "cphone"), b.c("Почта", "cemail")],
        [b.c("⬅️ Назад", "back")],
    ]
    return CardView(_clip("\n".join(lines)), rows)


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT_CHARS else text[: _MAX_TEXT_CHARS - 1] + "…"


_VIEWS = {
    "card": _view_card,
    "item_edit": _view_item_edit,
    "contact_edit": _view_contact_edit,
}


def render(session: ChatSession) -> CardView:
    """Рендерит вид, в котором находится сессия. Без черновика — подсказка, как начать заявку."""
    if session.order_draft is None:
        return CardView(
            "🪟 Черновика заказа нет. Напишите заявку, например:\n"
            "«Нужно окно 1000х1200, 2 шт. Иван, +375 29 000-00-21»."
        )
    view = session.ui.view if session.ui.view in _VIEWS else "card"
    return _VIEWS[view](session)


__all__ = ["Button", "CardView", "render", "short_name"]
