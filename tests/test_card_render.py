"""Рендер карточки черновика заказа: состав, контакты, недостающие поля, кнопки, экранирование."""

from src.bot.card import decode, render
from src.bot.card.render import _MAX_TEXT_CHARS, short_name
from src.models import ChatSession, CustomerContact, OrderDraft, OrderItem

DRAFT_ID = "ab12cd34"


def make_session(items=None, contact=None, version=1, ui_view="card", line_id=None, awaiting=None):
    draft = OrderDraft(
        draft_id=DRAFT_ID,
        version=version,
        items=items if items is not None else [],
        contact=contact or CustomerContact(),
    )
    session = ChatSession(chat_id=42, order_draft=draft)
    session.ui.view = ui_view
    session.ui.line_id = line_id
    session.ui.awaiting_input = awaiting
    return session


def ready_session():
    return make_session(
        [
            OrderItem(item_id="i1", product_type="Окно", width_mm=1000, height_mm=1200, quantity=2),
            OrderItem(item_id="i2", product_type="Дверь балконная", width_mm=900, height_mm=2000, quantity=1),
        ],
        CustomerContact(name="Павел", phone="+375 (29) 000-00-21", email="p@example.com"),
    )


def button_names(view):
    return [decode(b.data).name for row in view.buttons for b in row if b.data]


def test_card_without_draft_shows_a_hint():
    view = render(ChatSession(chat_id=42))
    assert "Черновика заказа нет" in view.text and "1000х1200" in view.text
    assert view.buttons == []


def test_ready_card_shows_items_contacts_and_save_button():
    view = render(ready_session())
    assert "1. Окно — 1000 × 1200 мм — 2 шт." in view.text
    assert "2. Дверь балконная — 900 × 2000 мм — 1 шт." in view.text
    assert "Павел" in view.text and "+375 (29) 000-00-21" in view.text and "p@example.com" in view.text
    assert "Всё заполнено" in view.text
    names = button_names(view)
    assert "ok" in names and "cancel" in names and "add" in names and "contact" in names
    assert "edit" in names and "del" in names


def test_save_button_carries_draft_id_and_version():
    view = render(ready_session())
    ok = next(b for row in view.buttons for b in row if b.data and decode(b.data).name == "ok")
    action = decode(ok.data)
    assert (action.draft_id, action.version) == (DRAFT_ID, 1)


def test_incomplete_card_has_no_save_button_and_lists_missing():
    session = make_session(
        [OrderItem(item_id="i1", product_type="Окно", quantity=2)],
        CustomerContact(name="Павел"),
    )
    view = render(session)
    assert "ok" not in button_names(view)
    assert "Не хватает" in view.text
    for part in ("ширина", "высота", "телефон"):
        assert part in view.text
    assert "количество" not in view.text.split("Не хватает")[1]  # заполненное не повторяется


def test_item_line_marks_each_missing_piece():
    session = make_session(
        [
            OrderItem(item_id="i1", width_mm=1000),
            OrderItem(item_id="i2", product_type="Окно", height_mm=1200, quantity=1),
        ]
    )
    view = render(session)
    assert "1. тип не указан — ширина 1000 мм, высота не указана — количество не указано" in view.text
    assert "2. Окно — высота 1200 мм, ширина не указана — 1 шт." in view.text


def test_empty_contacts_are_marked_and_email_is_optional():
    view = render(make_session([OrderItem(item_id="i1", product_type="Окно", width_mm=1, height_mm=1, quantity=1)]))
    assert "не указано" in view.text and "не указан" in view.text
    assert "не указана (необязательно)" in view.text


def test_user_text_is_html_escaped():
    session = make_session(
        [OrderItem(item_id="i1", product_type="<b>окно</b>", width_mm=1, height_mm=1, quantity=1)],
        CustomerContact(name="<script>", phone="+375 (29) 000-00-21"),
    )
    view = render(session)
    assert "<b>окно</b>" not in view.text and "&lt;b&gt;" in view.text
    assert "<script>" not in view.text


def test_long_values_are_clipped():
    assert len(short_name("о" * 200)) <= 49
    session = make_session(
        [
            OrderItem(item_id=f"i{n}", product_type="Окно " + "х" * 100, width_mm=1, height_mm=1, quantity=1)
            for n in range(1, 26)
        ]
    )
    view = render(session)
    assert len(view.text) <= _MAX_TEXT_CHARS + 1
    assert "ещё 5" in view.text


def test_item_edit_view_shows_fields_and_input_hint():
    session = ready_session()
    session.ui.view = "item_edit"
    session.ui.line_id = 2
    session.ui.awaiting_input = "item_size"
    view = render(session)
    assert "Изделие 2" in view.text and "1000х1200 мм" in view.text
    assert {"ftype", "fsize", "fqty", "back"} <= set(button_names(view))


def test_contact_view_shows_contacts_and_hint():
    session = ready_session()
    session.ui.view = "contact_edit"
    session.ui.awaiting_input = "contact_phone"
    view = render(session)
    assert "+375 29 000-00-21" in view.text
    assert {"cname", "cphone", "cemail", "back"} <= set(button_names(view))


def test_every_button_fits_telegram_limit():
    for view in (render(ready_session()), render(make_session([OrderItem(item_id="i1")]))):
        for row in view.buttons:
            for b in row:
                if b.data:
                    assert len(b.data.encode()) <= 64
