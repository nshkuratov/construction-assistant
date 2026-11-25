"""Сквозной офлайн-прогон через настоящие обработчики: неполная заявка → вопросы → черновик →
правки → сохранение → «Мои заказы». Подменены только сеть Telegram (``FakeBot``) и языковая
модель (``FakeEngine`` вызывает настоящие MCP-инструменты нового контракта).
"""

import pytest
from test_bot_handlers import CHAT, Harness, harness  # noqa: F401


@pytest.fixture
def h(harness):  # noqa: F811
    return harness


async def test_incomplete_request_to_saved_order(h: Harness):
    # 1. Неполная заявка: бот спрашивает размеры, а не контакты.
    await h.text("Нужно два окна")
    assert "ширина" in h.last_text()
    draft = h.store().load_session().order_draft
    assert len(draft.items) == 1 and draft.items[0].quantity == 2 and draft.items[0].width_mm is None

    # 2. Размеры дополняют ТОТ ЖЕ черновик; следующий вопрос — об имени и телефоне.
    await h.text("1000 на 1200")
    draft = h.store().load_session().order_draft
    assert (draft.items[0].width_mm, draft.items[0].height_mm) == (1000, 1200)
    assert "имя" in h.last_text() or "телефон" in h.last_text()

    # 3. Добавление и исправление изделий текстом.
    await h.text("добавь дверь балконная 900х2000 — 1 шт")
    await h.text("у первого окна ширина 1100")
    draft = h.store().load_session().order_draft
    assert len(draft.items) == 2
    assert (draft.items[0].width_mm, draft.items[0].height_mm, draft.items[0].quantity) == (1100, 1200, 2)
    assert (draft.items[1].product_type, draft.items[1].width_mm) == ("Дверь балконная", 900)

    # 4. Контакты; почта не блокирует.
    await h.text("Павел, +375 29 000-00-21")
    card = h.sent()[-1]
    assert "Всё заполнено" in card["text"]
    assert not h.orders.orders, "до подтверждения в таблице нет строки"

    # 5. Сохранение: одна строка, номер заказа, статус «Новый».
    await h.press(h.card_button("Сохранить заказ"))
    assert len(h.orders.orders) == 1
    order = h.orders.orders[0]
    assert order.telegram_user_id == CHAT and order.status == "Новый"
    assert f"Заказ № {order.order_id} сохранён" in h.last_text()
    assert h.store().load_session().order_draft is None

    # 6. «Мои заказы» показывает сохранённый заказ.
    await h.command("/orders")
    assert order.order_id in h.last_text() and "Новый" in h.last_text()


async def test_full_request_is_ready_immediately(h: Harness):
    await h.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    card = h.sent()[-1]
    assert "1. Окно — 1000 × 1200 мм — 2 шт." in card["text"]
    assert "Всё заполнено" in card["text"]
    assert "Сохранить заказ" in " ".join(h.buttons(card))


async def test_price_question_never_creates_an_order(h: Harness):
    await h.text("Сколько стоит остеклить балкон?")
    assert "стоимости" in h.last_text()
    assert h.store().load_session().order_draft is None
    assert h.orders.orders == []


async def test_reorder_flow_end_to_end(h: Harness):
    # Первый заказ сохранён.
    await h.text("Здравствуйте! Нужно окно 1000х1200, 2 шт. Павел, +375 29 000-00-21")
    await h.press(h.card_button("Сохранить заказ"))
    first = h.orders.orders[0].model_copy(deep=True)

    # Дозаказ текстом: новый черновик с подтверждением контактов, новый номер, вторая строка.
    await h.text(f"добавь ещё окно 1000х1000 — 1 шт к заказу {first.order_id}")
    draft = h.store().load_session().order_draft
    assert draft is not None and draft.contact.name == "Павел"
    await h.press(h.card_button("Сохранить заказ"))
    assert len(h.orders.orders) == 2
    assert h.orders.orders[0] == first, "первая строка не изменилась"
    second = h.orders.orders[1]
    assert second.order_id != first.order_id and second.status == "Новый"
    assert [(i.width_mm, i.height_mm, i.quantity) for i in second.items] == [(1000, 1000, 1)]

    # Менеджер перевёл первый заказ в работу: дозаказ к нему запрещён, статус виден без перезапуска.
    h.orders.orders[0].status = "В работе"
    await h.text(f"добавь ещё окно к заказу {first.order_id}")
    assert "менеджер" in h.last_text()
    assert len(h.orders.orders) == 2
    await h.command("/orders")
    assert "В работе" in h.last_text()
