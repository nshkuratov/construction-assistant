"""Скриптовый ``Engine`` для тестов и разработки бота без сети.

Он следует плейбуку по простым текстовым правилам и вызывает настоящие обработчики MCP-инструментов
в том же процессе, поэтому сессия заканчивается в том же состоянии, что и после настоящего харнесса.
Это не языковая модель: он понимает только заявку вида «<изделие> <размеры> <количество>» с именем и
телефоном, простые исправления («у первого окна ширина 1100», «добавь …», «удали второе»), вопрос
о стоимости, «мои заказы» и приветствие.
"""

import asyncio
import re

from src.config import Config
from src.mcp.cli import dispatch
from src.models import EngineOutcome
from src.session.store import SessionStore

_PRODUCTS = {
    "окно": "Окно",
    "окна": "Окно",
    "дверь": "Дверь",
    "двери": "Дверь",
    "дверь балконная": "Дверь балконная",
    "балконный блок": "Балконный блок",
}
_SIZE = r"\d+(?:[.,]\d+)?\s*(?:х|x|×|на)\s*\d+(?:[.,]\d+)?(?:\s*(?:мм|см|м))?"
_QTY = r"(?:\d+|один|одна|одно|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять)(?:\s*шт\.?|\s*штук[аи]?)?"
_ITEM = re.compile(
    rf"(?P<ptype>дверь\s+балконная|балконный\s+блок|окно|дверь)\b"
    rf"(?:\s+(?P<size>{_SIZE}))?"
    rf"(?:[\s,]*[—–-]?\s*(?P<qty>{_QTY}))?",
    re.IGNORECASE,
)
_QTY_FIRST = re.compile(rf"(?P<qty>{_QTY})\s+(?P<ptype>окна|окно|двери|дверь)\b", re.IGNORECASE)
_GREETING = re.compile(r"^(привет|здравствуйте|добрый\s+(день|вечер|утро)|салют)[!. ]*$", re.IGNORECASE)
_PRICE = re.compile(r"сколько\s+стоит|цена|поч[её]м", re.IGNORECASE)
_VAGUE = re.compile(r"как\s+у\s+него|как\s+у\s+неё|так\s+же|то\s+же\s+самое", re.IGNORECASE)
_MY_ORDERS = re.compile(r"мои\s+заказы|мой\s+заказ|статус\s+заказа", re.IGNORECASE)
_ORDER_ID = re.compile(r"\d{8}-[0-9A-Za-z]{4,}")
_MODIFY_WORDS = ("добав", "дозаказ", "измен", "дополн", "убер", "удал")
_PHONE = re.compile(r"\+?\d[\d\s()\-]{8,}\d")
_NAME_AFTER_PHONE = re.compile(r"тел\S*\s+\+?[\d\s()\-]+?\s*(?P<name>[а-яё]{2,})\s*$", re.IGNORECASE)
_NAME_BEFORE_PHONE = re.compile(r"(?P<name>[а-яё]{2,})\s*,\s*\+?\d", re.IGNORECASE)
_UPDATE_DIM = re.compile(
    r"(?P<num>первого|второго|третьего|четв[её]ртого)\s+\S+\s+(?P<dim>ширина|высота)\s+"
    r"(?P<value>\d+(?:[.,]\d+)?(?:\s*(?:мм|см|м))?)",
    re.IGNORECASE,
)
_SIZE_ONLY = re.compile(rf"^\s*{_SIZE}\s*$", re.IGNORECASE)
_REMOVE = re.compile(r"удали(?:ть)?\s+(?P<num>первое|второе|третье|четв[её]ртое)", re.IGNORECASE)
_ORDINALS = {
    "первого": 1,
    "второго": 2,
    "третьего": 3,
    "четвёртого": 4,
    "четвертого": 4,
    "первое": 1,
    "второе": 2,
    "третье": 3,
    "четвёртое": 4,
    "четвертое": 4,
}
_ORDER_EXAMPLE = "«Нужно окно 1000х1200, 2 шт. Иван, +375 29 000-00-21»"


def _canonical_type(word: str) -> str:
    return _PRODUCTS[" ".join(word.lower().split())]


def _size_fields(size: str | None) -> dict:
    """«70 на 210 см» → width/height с единицей у каждого значения (как велит плейбук)."""
    if not size:
        return {}
    unit = re.search(r"(мм|см|м)\s*$", size, re.IGNORECASE)
    parts = re.split(r"\s*(?:х|x|×|на)\s*", size, maxsplit=1)
    if len(parts) != 2:
        return {}
    width, height = parts[0].strip(), parts[1].strip()
    if unit and not re.search(r"(?:мм|см|м)$", width, re.IGNORECASE):
        width = f"{width} {unit[1].lower()}"
    return {"width": width, "height": height}


def _parse_items(text: str) -> list[dict]:
    items = []
    for m in _ITEM.finditer(text):
        item = {"product_type": _canonical_type(m["ptype"]), "source_text": m[0].strip()}
        item.update(_size_fields(m["size"]))
        if m["qty"]:
            item["quantity"] = m["qty"].strip()
        items.append(item)
    if items:
        return items
    for m in _QTY_FIRST.finditer(text):
        items.append(
            {"product_type": _canonical_type(m["ptype"]), "quantity": m["qty"].strip(), "source_text": m[0].strip()}
        )
    return items


def _parse_contact(text: str) -> dict:
    contact = {}
    if phone := _PHONE.search(text):
        contact["phone"] = phone[0].strip()
    if m := _NAME_AFTER_PHONE.search(text) or _NAME_BEFORE_PHONE.search(text):
        contact["name"] = m["name"].strip()
    return contact


class FakeEngine:
    def __init__(self, data_dir: str | None = None):
        self.data_dir = data_dir

    async def handle(self, chat_id: int, text: str) -> EngineOutcome:
        return await asyncio.to_thread(self._handle_sync, chat_id, text)

    def _handle_sync(self, chat_id: int, text: str) -> EngineOutcome:
        store = SessionStore(chat_id, self.data_dir)
        store.begin_turn()
        saved, Config.CA_CHAT_DIR = Config.CA_CHAT_DIR, str(store.dir.resolve())
        try:
            self._script(text.strip())
        finally:
            Config.CA_CHAT_DIR = saved
        outcome = store.load_session().turn_outcome
        return outcome or EngineOutcome(outcome="error", message="Не получилось обработать сообщение.")

    @staticmethod
    def _call(tool: str, **args) -> dict:
        envelope = dispatch(tool, args)
        if not envelope["ok"]:
            raise RuntimeError(f"{tool}: {envelope['error']['message']}")
        return envelope

    def _script(self, text: str) -> None:
        session = self._call("get_session")
        low = text.lower()
        if _PRICE.search(low):
            # Вопрос о стоимости — не заявка: черновик не создаём, цену не называем.
            message = f"Это вопрос о стоимости — я не считаю цены. Чтобы оформить заказ, напишите: {_ORDER_EXAMPLE}"
            self._call("finish_turn", outcome="answer", message=message)
            return
        if _GREETING.match(low):
            self._call("send_order_form")
            self._call("finish_turn", outcome="form")
            return
        modify = any(word in low for word in _MODIFY_WORDS)
        if not modify and (_MY_ORDERS.search(low) or _ORDER_ID.search(text)):
            return self._orders(text)
        draft = session.get("draft")
        if draft and _VAGUE.search(low):
            # Неоднозначная ссылка без понятного referent: уточняем, а не гадаем.
            question = "Уточните, пожалуйста, какое изделие повторить?"
            self._call("ask_question", question=question)
            self._call("finish_turn", outcome="question", message=question)
            return
        if draft and self._maybe_update(text, draft):
            return
        items = _parse_items(text)
        if not items:
            self._call(
                "finish_turn",
                outcome="answer",
                message=f"Я оформляю заказы на окна и двери. Напишите, например: {_ORDER_EXAMPLE}",
            )
            return
        contact = _parse_contact(text)
        env = self._call("propose_draft", items=items, contact=contact or None)
        self._finish_by_missing(env)

    def _finish_by_missing(self, env: dict) -> None:
        if env["ready"]:
            self._call(
                "finish_turn",
                outcome="draft",
                message="Черновик готов. Проверьте его и подтвердите сохранение.",
            )
            return
        question = f"Уточните, пожалуйста: {env['missing_fields'][0]}?"
        self._call("ask_question", question=question)
        self._call("finish_turn", outcome="question", message=question)

    def _maybe_update(self, text: str, draft: dict) -> bool:
        ops = []
        if _SIZE_ONLY.match(text):
            # Ответ размерами на вопрос о них: дополняем первое изделие без размеров.
            items = draft.get("items") or []
            target = next((n for n, it in enumerate(items, 1) if it.get("width_mm") is None), 1)
            ops.append({"op": "set_item_fields", "ref": {"number": target}, **_size_fields(text.strip())})
        elif m := _UPDATE_DIM.search(text):
            field = "width" if m["dim"].lower() == "ширина" else "height"
            ops.append(
                {"op": "set_item_fields", "ref": {"number": _ORDINALS[m["num"].lower()]}, field: m["value"].strip()}
            )
        elif m := _REMOVE.search(text):
            ops.append({"op": "remove_item", "ref": {"number": _ORDINALS[m["num"].lower()]}})
        elif "добав" in text.lower() and (items := _parse_items(text)):
            ops.extend({"op": "add_item", "item": item} for item in items)
        elif not _parse_items(text) and (contact := _parse_contact(text)):
            ops.append({"op": "set_contact", **contact})
        if not ops:
            return False
        env = self._call("update_draft", expected_version=draft["version"], ops=ops)
        self._finish_by_missing(env)
        return True

    def _orders(self, text: str = "") -> None:
        match = _ORDER_ID.search(text)
        try:
            if match:
                order = self._call("get_my_order", order_id=match[0])["order"]
                items = "; ".join(
                    f"{i['product_type'] or 'изделие'} {i['width_mm']}×{i['height_mm']} мм — {i['quantity']} шт."
                    for i in order["items"]
                )
                message = f"Заказ № {order['order_id']} — статус: {order['status']}. Состав: {items}."
            else:
                orders = self._call("list_my_orders")["orders"]
                if not orders:
                    message = "У вас пока нет заказов."
                else:
                    message = "Ваши заказы:\n" + "\n".join(f"№ {o['order_id']} — {o['status']}" for o in orders)
        except RuntimeError:
            if match:
                message = "Заказ с таким номером не найден. Проверьте номер по списку «мои заказы»."
            else:
                message = "Заказы сейчас недоступны. Попробуйте позже."
        self._call("finish_turn", outcome="answer", message=message)
