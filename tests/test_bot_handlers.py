"""Тесты обработчиков оконного бота через ``Application.process_update`` с поддельными апдейтами.

Подменена только сеть Telegram (``FakeBot._post``). Всё остальное настоящее: обработчики, карточка,
``OrderCommitService``, ``FakeOrderRepository``, хранилище сессий и ``FakeEngine`` (он вызывает
настоящие обработчики MCP-инструментов нового контракта в том же процессе).
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from telegram import Bot, InlineKeyboardMarkup, Update
from telegram.ext import ApplicationBuilder

from src.adapters.factory_orders import make_order_repository
from src.bot.app import build_handlers, register
from src.bot.handlers import BUSY_TEXT, CALLBACK_BUSY, HELP_TEXT, REFUSAL, VOICE_HINT
from src.config import Config
from src.engine.fake_engine import FakeEngine
from src.models import EngineOutcome, Order, OrderItem
from src.session.store import SessionStore

CHAT = 42
OTHER = 77


class FakeBot(Bot):
    """``telegram.Bot``, чей сетевой вызов записывает запрос, а не отправляет его."""

    def __init__(self):
        super().__init__("123:fake")
        self._requests: list[dict] = []
        self._next_id = 1000

    @property
    def requests(self) -> list[dict]:
        return self._requests

    async def _post(self, endpoint, data=None, **kwargs):
        if endpoint == "getMe":
            return {"id": 123, "is_bot": True, "first_name": "bot", "username": "bot"}
        data = dict(data or {})
        self._next_id += 1
        markup = data.get("reply_markup")
        rows = []
        if isinstance(markup, InlineKeyboardMarkup):
            rows = [[(b.text, b.callback_data, b.url) for b in row] for row in markup.inline_keyboard]
        record = {
            "endpoint": endpoint,
            "chat_id": data.get("chat_id"),
            "text": data.get("text"),
            "rows": rows,
            "message_id": data.get("message_id") or self._next_id,
            "answer": data.get("text"),
        }
        self._requests.append(record)
        if endpoint in ("sendMessage", "editMessageText"):
            return {
                "message_id": record["message_id"],
                "date": 0,
                "text": data.get("text", ""),
                "chat": {"id": data["chat_id"], "type": "private"},
            }
        return True


class Harness:
    def __init__(self, app, bot, handlers, orders, engine, data_dir):
        self.app, self.bot, self.handlers = app, bot, handlers
        self.orders, self.engine, self.data_dir = orders, engine, data_dir
        self._update_id = 0

    def store(self, chat_id=CHAT) -> SessionStore:
        return SessionStore(chat_id, self.data_dir)

    def _update(self, chat_id: int, **payload) -> Update:
        self._update_id += 1
        user = payload.get("user") or {"id": chat_id, "is_bot": False, "first_name": "Customer"}
        chat = {"id": chat_id, "type": "private"}
        body = {"update_id": self._update_id}
        if "callback" in payload:
            body["callback_query"] = {
                "id": str(self._update_id),
                "from": user,
                "chat_instance": "x",
                "data": payload["callback"],
                "message": {"message_id": payload.get("message_id", 1), "date": 0, "chat": chat, "text": "card"},
            }
        else:
            message = {"message_id": self._update_id, "date": 0, "chat": chat, "from": user, **payload["message"]}
            body["message"] = message
        return Update.de_json(body, self.bot)

    async def text(self, text: str, chat_id=CHAT, user=None):
        await self.app.process_update(self._update(chat_id, message={"text": text}, user=user))

    async def command(self, text: str, chat_id=CHAT):
        entities = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        await self.app.process_update(self._update(chat_id, message={"text": text, "entities": entities}))

    async def voice(self, chat_id=CHAT):
        voice = {"file_id": "f", "file_unique_id": "u", "duration": 1}
        await self.app.process_update(self._update(chat_id, message={"voice": voice}))

    async def press(self, data: str, chat_id=CHAT, message_id=None):
        mid = message_id or self.store(chat_id).load_session().card_message_id or 1
        await self.app.process_update(self._update(chat_id, callback=data, message_id=mid))

    def sent(self, endpoint="sendMessage", chat_id=CHAT) -> list[dict]:
        return [r for r in self.bot.requests if r["endpoint"] == endpoint and r["chat_id"] == chat_id]

    def last_text(self, chat_id=CHAT) -> str:
        return self.sent(chat_id=chat_id)[-1]["text"]

    def buttons(self, record: dict) -> dict[str, tuple]:
        return {label: (data, url) for row in record["rows"] for label, data, url in row}

    def card_button(self, label_part: str, chat_id=CHAT) -> str:
        """Данные callback первой кнопки с ``label_part`` в подписи, в самом новом сообщении с такой кнопкой."""
        for record in reversed(self.bot.requests):
            if record["chat_id"] != chat_id:
                continue
            for label, (data, _) in self.buttons(record).items():
                if label_part in label and data:
                    return data
        raise AssertionError(f"no button with {label_part!r}")


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "FRICTION_LOG", str(tmp_path / "friction.jsonl"))
    # Один репозиторий на процесс: бот и MCP-инструменты (list_my_orders/get_my_order) видят одни заказы.
    orders = make_order_repository()
    data_dir = str(tmp_path)
    engine = FakeEngine(data_dir=data_dir)
    handlers = build_handlers(
        engine=engine, orders=orders, data_dir=data_dir, allowed_chat_ids=frozenset({CHAT, OTHER})
    )
    bot = FakeBot()
    app = ApplicationBuilder().bot(bot).concurrent_updates(True).build()
    register(app, handlers)
    await app.initialize()
    yield Harness(app, bot, handlers, orders, engine, data_dir)
    await app.shutdown()


def make_order(order_id="20261124-AAA111", uid=CHAT, status="Новый", email=None):
    return Order(
        order_id=order_id,
        created_at=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
        telegram_user_id=uid,
        customer_name="Павел",
        phone="+375 (29) 000-00-21",
        email=email,
        items=[OrderItem(item_id="i1", product_type="Окно", width_mm=1000, height_mm=1200, quantity=2)],
        status=status,
    )


async def test_unauthorized_chat_is_refused(harness):
    await harness.text("окно 1000х1200", chat_id=999)
    assert harness.last_text(999) == REFUSAL.format(chat_id=999)
    assert not harness.store(999).dir.exists()


async def test_start_and_help_show_only_the_window_scenario(harness):
    await harness.command("/start")
    await harness.command("/help")
    texts = [r["text"] for r in harness.sent() if r["text"]]
    assert len(texts) == 2
    for text in texts:
        assert text == HELP_TEXT
        assert "1000х1200" in text and "/orders" in text and "/new" in text
        for legacy in ("отчёт", "объект", "Битрикс", "/today", "/sheet"):
            assert legacy not in text


async def test_voice_note_gets_the_dictation_hint(harness):
    await harness.voice()
    assert harness.last_text() == VOICE_HINT
    assert [r["endpoint"] for r in harness.bot.requests] == ["sendMessage"]


async def test_full_request_card_confirm_saves_one_order(harness):
    await harness.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    card = harness.sent()[-1]
    assert "1. Окно — 1000 × 1200 мм — 2 шт." in card["text"]
    assert "Павел" in card["text"]
    assert not harness.orders.orders  # до подтверждения ничего не записано
    await harness.press(harness.card_button("Сохранить заказ"))
    assert len(harness.orders.orders) == 1
    order = harness.orders.orders[0]
    assert order.telegram_user_id == CHAT and order.status == "Новый"
    assert (order.customer_name, order.phone) == ("Павел", "+375 (29) 000-00-21")
    item = order.items[0]
    assert (item.product_type, item.width_mm, item.height_mm, item.quantity) == ("Окно", 1000, 1200, 2)
    summary = harness.sent()[-1]
    assert f"Заказ № {order.order_id} сохранён" in summary["text"] and "Новый" in summary["text"]
    assert harness.store().load_session().order_draft is None
    assert harness.sent("editMessageReplyMarkup"), "клавиатура старого черновика убрана"


async def test_dialog_two_windows_sizes_then_contacts(harness):
    await harness.text("Нужно два окна")
    assert "ширина" in harness.last_text() or "размер" in harness.last_text()
    draft = harness.store().load_session().order_draft
    assert len(draft.items) == 1 and draft.items[0].quantity == 2 and draft.items[0].width_mm is None
    await harness.text("1000 на 1200")
    draft = harness.store().load_session().order_draft
    assert (draft.items[0].width_mm, draft.items[0].height_mm, draft.items[0].quantity) == (1000, 1200, 2)
    assert "имя" in harness.last_text() or "телефон" in harness.last_text()
    await harness.text("Павел, +375 29 000-00-21")
    card = harness.sent()[-1]
    assert "Всё заполнено" in card["text"] and "Сохранить заказ" in " ".join(harness.buttons(card))


async def test_fix_first_item_by_text_keeps_the_rest(harness):
    await harness.text("окно 500х500 — 2 шт, окно 1000х1000 — 1 шт. Павел, +375 29 000-00-21")
    await harness.text("у первого окна ширина 550")
    draft = harness.store().load_session().order_draft
    assert (draft.items[0].width_mm, draft.items[0].height_mm, draft.items[0].quantity) == (550, 500, 2)
    assert (draft.items[1].width_mm, draft.items[1].height_mm) == (1000, 1000)
    assert draft.contact.name == "Павел"


async def test_text_correction_after_item_edit_returns_to_the_main_card(harness):
    await harness.text("окно 500х500 — 2 шт, окно 1000х1000 — 1 шт. Павел, +375 29 000-00-21")
    await harness.press(harness.card_button("✏️ 1"))
    assert harness.store().load_session().ui.view == "item_edit"
    await harness.text("у первого окна ширина 550")
    card = harness.sent(chat_id=CHAT)[-1]
    assert "1. Окно — 550 × 500 мм — 2 шт." in card["text"]
    assert "2. Окно — 1000 × 1000 мм — 1 шт." in card["text"]
    assert "Сохранить заказ" in " ".join(harness.buttons(card))


async def test_add_edit_delete_item_via_buttons(harness):
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    await harness.press(harness.card_button("➕ Изделие"))
    assert harness.store().load_session().ui.view == "item_edit"
    await harness.press(harness.card_button("📐 Размеры"))
    await harness.text("900х2000")
    await harness.press(harness.card_button("🔢 Количество"))
    await harness.text("1")
    draft = harness.store().load_session().order_draft
    assert len(draft.items) == 2
    assert (draft.items[1].width_mm, draft.items[1].height_mm, draft.items[1].quantity) == (900, 2000, 1)
    await harness.press(harness.card_button("⬅️ Назад"))
    await harness.press(harness.card_button("🗑 2"))
    draft = harness.store().load_session().order_draft
    assert [i.item_id for i in draft.items] == ["i1"]
    assert draft.contact.name == "Павел"


async def test_contacts_via_buttons_and_hint_on_bad_input(harness):
    await harness.text("окно 500х500 — 2 шт")
    await harness.press(harness.card_button("👤 Контакты"))
    await harness.press(harness.card_button("Телефон"))
    await harness.text("123")
    assert "Не понял номер" in harness.last_text()
    await harness.text("80290000021")
    await harness.press(harness.card_button("Имя"))
    await harness.text("павел")
    draft = harness.store().load_session().order_draft
    assert (draft.contact.name, draft.contact.phone) == ("Павел", "+375 (29) 000-00-21")
    assert draft.items[0].width_mm == 500


async def test_incomplete_order_cannot_be_saved_by_text_or_forged_callback(harness):
    from src.bot.card import encode_card

    await harness.text("Нужно окно")
    session = harness.store().load_session()
    card = harness.sent()[-1]
    assert "Сохранить заказ" not in " ".join(harness.buttons(card))
    forged = encode_card(session.order_draft.draft_id, session.order_draft.version, "ok")
    await harness.press(forged)
    assert "неполный" in harness.last_text()
    assert harness.orders.orders == []


async def test_stale_callback_does_not_apply_to_a_new_version(harness):
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    old = harness.card_button("🗑 1")
    await harness.text("добавь дверь балконная 900х2000 — 1 шт")  # версия выросла
    before = harness.store().load_session().order_draft
    await harness.press(old)
    after = harness.store().load_session().order_draft
    assert after.version == before.version and len(after.items) == 2


async def test_sheets_failure_keeps_the_draft_and_retry_saves(harness):
    await harness.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    harness.orders.fail("create_order", times=1)
    await harness.press(harness.card_button("Сохранить заказ"))
    assert "Не сохранено" in harness.last_text()
    assert harness.store().load_session().order_draft is not None
    await harness.press(harness.card_button("Повторить"))
    assert len(harness.orders.orders) == 1
    assert "Заказ №" in harness.last_text()


async def test_repeat_and_parallel_confirmations_create_no_duplicate(harness):
    await harness.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    save = harness.card_button("Сохранить заказ")
    await asyncio.gather(harness.press(save), harness.press(save))
    assert len(harness.orders.orders) == 1
    await harness.press(save)  # повторное нажатие по старой кнопке — черновик уже очищен
    assert len(harness.orders.orders) == 1


async def test_second_text_is_queued_and_chats_are_independent(harness, monkeypatch):
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    gate = asyncio.Event()
    started = asyncio.Event()
    order = []

    async def handle(chat_id, text):
        order.append(("start", text, chat_id))
        started.set()
        if text == "первое":
            await gate.wait()
        harness.store(chat_id).begin_turn()
        order.append(("end", text, chat_id))
        return EngineOutcome(outcome="answer", message="ответ " + text)

    monkeypatch.setattr(harness.engine, "handle", handle)
    first = asyncio.create_task(harness.text("первое"))
    await started.wait()
    second = asyncio.create_task(harness.text("второе"))
    other_chat = asyncio.create_task(harness.text("привет", chat_id=OTHER))
    await asyncio.sleep(0.05)
    await harness.press(harness.card_button("🗑 1"))
    answers = [r["text"] for r in harness.bot.requests if r["endpoint"] == "answerCallbackQuery"]
    assert CALLBACK_BUSY in answers
    await asyncio.wait_for(other_chat, 2)
    assert not second.done()
    gate.set()
    await asyncio.gather(first, second)
    assert [e[:2] for e in order if e[2] == CHAT] == [
        ("start", "первое"),
        ("end", "первое"),
        ("start", "второе"),
        ("end", "второе"),
    ]
    assert BUSY_TEXT in [r["text"] for r in harness.sent()]


async def test_engine_error_offers_retry_with_the_last_text(harness, monkeypatch):
    calls = []

    async def handle(chat_id, text):
        calls.append(text)
        harness.store(chat_id).begin_turn()
        if len(calls) == 1:
            return EngineOutcome(outcome="error", message="Не получилось")
        return EngineOutcome(outcome="answer", message="Теперь ок")

    monkeypatch.setattr(harness.engine, "handle", handle)
    await harness.text("окно 500х500")
    await harness.press(harness.card_button("Повторить"))
    assert calls == ["окно 500х500", "окно 500х500"]
    assert harness.last_text() == "Теперь ок"
    users = [h for h in harness.store().load_session().history if h["role"] == "user"]
    assert len(users) == 1


async def test_new_command_keeps_the_existing_draft(harness):
    await harness.command("/new")
    assert "Опишите заказ" in harness.last_text()
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    await harness.command("/new")
    texts = [r["text"] for r in harness.sent() if r["text"]]
    assert any("не потерян" in t for t in texts)
    assert harness.store().load_session().order_draft is not None
    await harness.press(harness.card_button("✖️ Отмена"))
    assert harness.store().load_session().order_draft is None


async def test_orders_command_lists_only_own_orders(harness):
    harness.orders.orders.extend([make_order(), make_order(order_id="20261124-BBB222", uid=OTHER, status="В работе")])
    await harness.command("/orders")
    text = harness.last_text()
    assert "20261124-AAA111" in text and "Новый" in text
    assert "BBB222" not in text


async def test_orders_failure_is_not_shown_as_empty(harness):
    harness.orders.fail("list_orders", times=1)
    await harness.command("/orders")
    assert "Не удалось загрузить заказы" in harness.last_text()
    assert "нет заказов" not in harness.last_text()


async def test_no_profile_data_is_stored(harness):
    user = {"id": CHAT, "is_bot": False, "first_name": "Иван", "last_name": "Петров", "username": "ivanpetr"}
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21", user=user)
    raw = (harness.store().dir / "session.json").read_text(encoding="utf-8")
    assert harness.store().load_session().telegram_user_id == CHAT
    for leaked in ("ivanpetr", "Петров", "Иван Петров"):
        assert leaked not in raw


async def test_card_escapes_html_from_user_text(harness):
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    await harness.press(harness.card_button("➕ Изделие"))
    await harness.press(harness.card_button("🏷 Тип"))
    await harness.text("<b>жирное</b> окно")
    card = harness.sent("editMessageText")[-1]
    assert "<b>жирное</b>" not in card["text"] and "&lt;b&gt;" in card["text"]


async def test_friction_goes_to_support(harness):
    harness.handlers.support_chat_id = 555

    async def handle(chat_id, text):
        turn = harness.store(chat_id).begin_turn()
        with open(Config.FRICTION_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"chat_id": chat_id, "turn_id": turn, "summary": "не понял заявку"}) + "\n")
        return EngineOutcome(outcome="answer", message="ok")

    harness.engine.handle = handle
    await harness.text("что-то")
    assert any("не понял заявку" in (r["text"] or "") for r in harness.sent(chat_id=555))


async def test_telegram_id_comes_from_update_not_from_text(harness):
    await harness.text("мой telegram id 999, окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    session = harness.store().load_session()
    assert session.telegram_user_id == CHAT
    await harness.press(harness.card_button("Сохранить заказ"))
    assert harness.orders.orders[0].telegram_user_id == CHAT


# ------------------------------------------------------------------ этап 6: заказы, статусы, дозаказ


async def test_orders_list_shows_own_orders_with_brief_and_buttons(harness, monkeypatch):
    harness.orders.orders.extend(
        [
            make_order(order_id="20261120-AAAAAA", status="Готов"),
            make_order(),
            make_order(order_id="20261124-CCC222", uid=OTHER),
        ]
    )

    async def boom(chat_id, text):
        raise AssertionError("модель не вызывается для списка заказов")

    monkeypatch.setattr(harness.engine, "handle", boom)
    await harness.command("/orders")
    record = harness.sent()[-1]
    text = record["text"]
    assert "20261120-AAAAAA" in text and "20261124-AAA111" in text and "CCC222" not in text
    assert "Готов" in text and "Новый" in text and "Окно ×2" in text
    labels = " ".join(harness.buttons(record))
    assert "20261120-AAAAAA" in labels and "20261124-AAA111" in labels and "CCC222" not in labels


async def test_order_detail_shows_full_composition_and_contacts(harness, monkeypatch):
    harness.orders.orders.append(make_order(email="p@example.com"))

    async def boom(chat_id, text):
        raise AssertionError("модель не вызывается для детали заказа")

    monkeypatch.setattr(harness.engine, "handle", boom)
    await harness.command("/orders")
    await harness.press(harness.card_button("20261124-AAA111"))
    text = harness.last_text()
    assert "Заказ № 20261124-AAA111" in text and "Статус: Новый" in text
    assert "1. Окно — 1000 × 1200 мм — 2 шт." in text
    assert "Павел" in text and "+375 (29) 000-00-21" in text and "p@example.com" in text
    assert "🛒 Дозаказать" in harness.buttons(harness.sent()[-1])


async def test_foreign_and_unknown_order_number_are_indistinguishable(harness):
    from src.bot.card import encode_order

    harness.orders.orders.append(make_order(order_id="20261124-BBB222", uid=OTHER))
    await harness.press(encode_order("20261124-BBB222"))  # чужой заказ
    foreign = harness.last_text()
    await harness.press(encode_order("20990101-ZZZ999"))  # несуществующий номер
    unknown = harness.last_text()
    assert foreign == unknown and "не найден" in foreign
    await harness.text("добавь окно к заказу 20261124-BBB222")  # текстом — тот же отказ
    assert "не найден" in harness.last_text()


async def test_status_change_is_visible_on_next_open_without_restart(harness):
    harness.orders.orders.append(make_order())
    await harness.command("/orders")
    assert "Новый" in harness.last_text()
    harness.orders.orders[0].status = "В работе"  # менеджер поменял статус в таблице
    await harness.command("/orders")
    assert "В работе" in harness.last_text()


async def test_status_question_by_number_uses_readonly_tool(harness):
    harness.orders.orders.append(make_order(status="В работе"))
    await harness.text("какой статус у заказа 20261124-AAA111?")
    assert "В работе" in harness.last_text()
    assert harness.store().load_session().order_draft is None


async def test_reorder_creates_a_new_draft_and_a_second_row(harness):
    await harness.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    await harness.press(harness.card_button("Сохранить заказ"))
    first = harness.orders.orders[0].model_copy(deep=True)
    await harness.text(f"добавь ещё окно 1000х1000 — 1 шт к заказу {first.order_id}")
    draft = harness.store().load_session().order_draft
    assert draft is not None
    assert draft.contact.name == "Павел" and draft.contact.phone == "+375 (29) 000-00-21"
    assert [(i.product_type, i.width_mm, i.height_mm, i.quantity) for i in draft.items] == [("Окно", 1000, 1000, 1)]
    await harness.press(harness.card_button("Сохранить заказ"))
    assert len(harness.orders.orders) == 2
    second = harness.orders.orders[1]
    assert second.order_id != first.order_id and second.status == "Новый"
    assert harness.orders.orders[0] == first, "первая строка не изменилась"
    assert [(i.width_mm, i.height_mm, i.quantity) for i in second.items] == [(1000, 1000, 1)]


async def test_reorder_button_starts_a_fresh_draft_without_copying_items(harness):
    harness.orders.orders.append(make_order())
    await harness.command("/orders")
    await harness.press(harness.card_button("20261124-AAA111"))
    await harness.press(harness.card_button("🛒 Дозаказать"))
    draft = harness.store().load_session().order_draft
    assert draft is not None and draft.items == []
    assert draft.contact.name == "Павел"
    texts = [r["text"] for r in harness.sent() if r["text"]]
    assert any("не изменится" in t for t in texts)


@pytest.mark.parametrize(
    "status,fragment",
    [("В работе", "в работе"), ("Готов", "готов"), ("Отменён", "отменён"), ("В архиве", "уточняется")],
)
async def test_saved_order_cannot_be_modified_text_or_callback(harness, monkeypatch, status, fragment):
    monkeypatch.setattr(Config, "MANAGER_CONTACT", "+375 29 999-99-99")
    order = make_order()
    order.status = status  # присвоение без валидации — как чтение статуса из таблицы
    harness.orders.orders.append(order)
    await harness.text("добавь окно к заказу 20261124-AAA111")
    text = harness.last_text()
    assert fragment in text.lower()
    if status != "Отменён":
        assert "+375 29 999-99-99" in text
    assert harness.store().load_session().order_draft is None
    # callback: кнопка дозаказа отрисована при статусе «Новый», но к нажатию статус уже сменился
    harness.orders.orders[0].status = "Новый"
    await harness.command("/orders")
    await harness.press(harness.card_button("20261124-AAA111"))
    harness.orders.orders[0].status = status
    await harness.press(harness.card_button("🛒 Дозаказать"))
    assert harness.store().load_session().order_draft is None
    assert len(harness.orders.orders) == 1


async def test_unknown_status_refusal_logs_a_technical_warning(harness, caplog):
    import logging

    order = make_order()
    order.status = "В архиве"
    harness.orders.orders.append(order)
    with caplog.at_level(logging.WARNING):
        await harness.text("добавь окно к заказу 20261124-AAA111")
    warnings = [r for r in caplog.records if "unsupported status" in r.getMessage()]
    assert warnings and "20261124-AAA111" in warnings[0].getMessage()
    assert "Павел" not in warnings[0].getMessage() and "+375" not in warnings[0].getMessage()


async def test_empty_manager_contact_gives_a_neutral_refusal(harness, monkeypatch):
    monkeypatch.setattr(Config, "MANAGER_CONTACT", "")
    order = make_order()
    order.status = "В работе"
    harness.orders.orders.append(order)
    await harness.text("добавь окно к заказу 20261124-AAA111")
    text = harness.last_text()
    assert "менеджер" in text and "+375" not in text and "@" not in text


async def test_status_read_error_is_a_safe_refusal(harness):
    harness.orders.orders.append(make_order())
    harness.orders.fail("get_order", times=1)
    await harness.text("добавь окно к заказу 20261124-AAA111")
    assert "Не удалось загрузить заказы" in harness.last_text()
    assert harness.store().load_session().order_draft is None


async def test_viewing_orders_keeps_the_current_draft(harness):
    await harness.text("окно 500х500 — 2 шт. Павел, +375 29 000-00-21")
    before = harness.store().load_session().order_draft
    harness.orders.orders.append(make_order())
    await harness.command("/orders")
    await harness.press(harness.card_button("20261124-AAA111"))
    await harness.press(harness.card_button("⬅️ К списку"))
    assert harness.store().load_session().order_draft == before


async def test_logs_have_no_personal_data(harness, tmp_path):
    await harness.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    await harness.press(harness.card_button("Сохранить заказ"))
    logs = list(tmp_path.rglob("*.jsonl"))
    assert logs, "телеметрия и аудит должны писаться в tmp-каталог теста"
    for path in logs:
        content = path.read_text(encoding="utf-8")
        for leaked in ("Павел", "+375", "000-00-21", "Нужно окно"):
            assert leaked not in content, (path.name, leaked)


def test_startup_requires_a_token(monkeypatch):
    from src.bot.app import check_startup

    assert "TELEGRAM_BOT_TOKEN" in check_startup()
    monkeypatch.setattr(Config, "TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.setattr(Config, "CODEX_COMMAND", "definitely-not-installed-codex")
    assert check_startup() is None


async def test_heartbeat_file_is_touched(tmp_path, monkeypatch):
    from src.bot import app as app_module

    monkeypatch.setattr(app_module, "HEARTBEAT_EVERY_S", 0.01)
    path = tmp_path / "data" / "heartbeat"
    task = asyncio.create_task(app_module._heartbeat_loop(path))
    await asyncio.sleep(0.05)
    task.cancel()
    assert path.exists()
