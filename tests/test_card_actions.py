"""Конечный автомат карточки черновика заказа: кнопки, текстовый ввод полей, устаревание."""

import pytest

from src.bot.card import CallbackError, decode, encode_card
from src.bot.card.actions import CancelIntent, CommitIntent, apply, apply_text
from src.models import ChatSession, CustomerContact, OrderDraft, OrderItem

DRAFT_ID = "ab12cd34"


def make_session(items=None, contact=None, version=1, **draft_kw):
    draft = OrderDraft(
        draft_id=DRAFT_ID,
        version=version,
        items=items if items is not None else [],
        contact=contact or CustomerContact(),
        **draft_kw,
    )
    return ChatSession(chat_id=42, order_draft=draft)


def make_item(n=1, **kw):
    return OrderItem(item_id=f"i{n}", **kw)


def full_items():
    return [
        make_item(1, product_type="Окно", width_mm=1000, height_mm=1200, quantity=2),
        make_item(2, product_type="Дверь балконная", width_mm=900, height_mm=2000, quantity=1),
    ]


def full_contact():
    return CustomerContact(name="Павел", phone="+375 (29) 000-00-21", email="p@example.com")


def press(session, name, arg=None, version=None, draft_id=DRAFT_ID):
    return apply(session, decode(encode_card(draft_id, version or session.order_draft.version, name, arg)))


def test_ok_on_ready_draft_returns_commit_intent_without_changes():
    session = make_session(full_items(), full_contact())
    result = press(session, "ok")
    assert result.intent == CommitIntent(DRAFT_ID, 1)
    assert not result.stale and result.session.order_draft.version == 1


def test_ok_on_incomplete_draft_is_refused_with_missing_list():
    session = make_session([make_item(1, product_type="Окно")], full_contact())
    result = press(session, "ok")
    assert result.intent is None
    assert "Не хватает" in result.notice and "ширина" in result.notice
    assert result.session.order_draft == session.order_draft


@pytest.mark.parametrize("version,draft_id", [(99, DRAFT_ID), (1, "deadbeef")])
def test_stale_callback_changes_nothing(version, draft_id):
    session = make_session(full_items(), full_contact())
    result = apply(session, decode(encode_card(draft_id, version, "del", 1)))
    assert result.stale and result.session == session


def test_del_removes_exactly_the_numbered_item_and_bumps_version():
    session = make_session(full_items(), full_contact())
    result = press(session, "del", 1)
    draft = result.session.order_draft
    assert [i.item_id for i in draft.items] == ["i2"] and draft.version == 2


def test_add_appends_empty_item_and_opens_editor():
    session = make_session(full_items(), full_contact())
    result = press(session, "add")
    draft = result.session.order_draft
    assert draft.items[-1] == OrderItem(item_id="i3")
    assert (result.session.ui.view, result.session.ui.line_id) == ("item_edit", 3)
    assert draft.version == 2


def test_edit_opens_item_without_version_bump():
    session = make_session(full_items(), full_contact())
    result = press(session, "edit", 2)
    assert (result.session.ui.view, result.session.ui.line_id) == ("item_edit", 2)
    assert result.session.order_draft.version == 1


def test_edit_and_del_of_unknown_number_are_noops():
    session = make_session(full_items(), full_contact())
    assert press(session, "edit", 9).session == session
    assert press(session, "del", 9).session == session


def test_cancel_returns_intent():
    session = make_session(full_items(), full_contact())
    assert press(session, "cancel").intent == CancelIntent(DRAFT_ID)


def test_contact_and_back_switch_views():
    session = make_session(full_items(), full_contact())
    result = press(session, "contact")
    assert result.session.ui.view == "contact_edit"
    result = press(result.session, "back")
    assert result.session.ui.view == "card"


def test_field_buttons_set_awaiting_input():
    session = make_session(full_items(), full_contact())
    editing = press(session, "edit", 1).session
    assert press(editing, "fsize").session.ui.awaiting_input == "item_size"
    assert press(session, "contact").session.ui.awaiting_input is None
    assert press(press(session, "contact").session, "cphone").session.ui.awaiting_input == "contact_phone"


def test_text_without_awaiting_input_goes_to_the_engine():
    session = make_session(full_items(), full_contact())
    result = apply_text(session, "у первого окна ширина 1100")
    assert result.unparsed_text == "у первого окна ширина 1100"
    assert result.session == session


def _awaiting(session, name, arg=None):
    if session.ui.view == "card" and name.startswith("f"):
        session = press(session, "edit", 1).session
    return press(session, name, arg).session


@pytest.mark.parametrize(
    "text,width,height",
    [("1000х1200", 1000, 1200), ("70 на 210 см", 700, 2100), ("100 x 120", 100, 120)],
)
def test_size_input_is_normalized_by_python(text, width, height):
    session = _awaiting(make_session(full_items(), full_contact()), "fsize")
    result = apply_text(session, text)
    item = result.session.order_draft.items[0]
    assert (item.width_mm, item.height_mm) == (width, height)
    assert result.session.ui.awaiting_input is None and result.session.order_draft.version == 2
    # остальные изделия и контакты не тронуты
    assert result.session.order_draft.items[1] == full_items()[1]
    assert result.session.order_draft.contact == full_contact()


@pytest.mark.parametrize("text", ["широкое", "0х100", "-5х100", "100.05х200"])
def test_bad_size_input_keeps_the_field_and_shows_a_hint(text):
    session = _awaiting(make_session(full_items(), full_contact()), "fsize")
    result = apply_text(session, text)
    assert result.notice and result.session.order_draft == session.order_draft
    assert result.session.ui.awaiting_input == "item_size"


def test_type_quantity_and_contact_inputs_are_normalized():
    session = _awaiting(make_session(full_items(), full_contact()), "ftype")
    session = apply_text(session, "  дверь   балконная ").session
    assert session.order_draft.items[0].product_type == "дверь балконная"
    session = apply_text(press(session, "fqty").session, "две").session
    assert session.order_draft.items[0].quantity == 2
    session = press(session, "contact").session
    session = apply_text(press(session, "cname").session, "анна").session
    assert session.order_draft.contact.name == "Анна"
    session = apply_text(press(session, "cphone").session, "80291112233").session
    assert session.order_draft.contact.phone == "+375 (29) 111-22-33"
    session = apply_text(press(session, "cemail").session, "a@b.by").session
    assert session.order_draft.contact.email == "a@b.by"
    assert session.order_draft.items[1] == full_items()[1]


@pytest.mark.parametrize("name,text", [("fqty", "ноль"), ("cname", "  "), ("cphone", "123"), ("cemail", "нет-почты")])
def test_bad_field_input_shows_a_hint_and_keeps_waiting(name, text):
    session = _awaiting(make_session(full_items(), full_contact()), name)
    result = apply_text(session, text)
    assert result.notice and result.session.ui.awaiting_input is not None
    assert result.session.order_draft == session.order_draft


def test_forged_ok_callback_cannot_save_an_incomplete_draft():
    session = make_session([make_item(1, product_type="Окно")], CustomerContact(name="Павел"))
    result = press(session, "ok", version=1)
    assert result.intent is None and "Не хватает" in result.notice


def test_decode_rejects_garbage():
    with pytest.raises(CallbackError):
        decode("c1:ab:1:ok:extra:parts")
