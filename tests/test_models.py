from datetime import date

import pytest
from pydantic import ValidationError

from src.models import ChatSession, CrmEntry, Draft, DraftLine, Position


@pytest.mark.parametrize(("mode", "value"), [("add", 0), ("set", -1), ("add", None), ("clear", 5)])
def test_invalid_line_values_are_rejected(mode, value):
    with pytest.raises(ValidationError):
        DraftLine(line_id=1, position_id=5, mode=mode, value=value)


def test_valid_lines():
    assert DraftLine(line_id=1, position_id=5, mode="add", value=0.5).value == 0.5
    assert DraftLine(line_id=2, position_id=5, mode="clear").value is None


def test_unknown_keys_are_forbidden():
    with pytest.raises(ValidationError):
        DraftLine(line_id=1, position_id=5, mode="add", value=1, volume=2)


def test_draft_version_starts_at_one():
    Draft(draft_id="ab12cd34", site_id="s", day=date(2026, 11, 3))
    with pytest.raises(ValidationError):
        Draft(draft_id="ab12cd34", version=0, site_id="s", day=date(2026, 11, 3))


def test_unresolved_line_carries_candidates():
    line = DraftLine(line_id=1, mode="add", value=3, candidates=[48, 49])
    assert line.position_id is None and line.candidates == [48, 49]


def test_position_totals_are_computed_not_supplied():
    p = Position(id=1, name="x", unit="м", unit_norm="м", planned=10, values={"2026-01-01": 2.5, "2026-01-02": 1})
    assert (p.done_total, p.left) == (3.5, 6.5)
    assert p.model_dump()["left"] == 6.5
    lie = Position(id=1, name="x", unit="м", unit_norm="м", planned=10, done_total=99, left=99)
    assert (lie.done_total, lie.left) == (0.0, 10.0)  # переданные итоги игнорируются
    assert Position.model_validate(p.model_dump()) == p


def test_session_round_trips_through_json():
    s = ChatSession(chat_id=7, draft=Draft(draft_id="a", site_id="s", day=date(2026, 11, 3)))
    assert ChatSession.model_validate_json(s.model_dump_json()) == s


def test_crm_entry_requires_a_value():
    with pytest.raises(ValidationError):
        CrmEntry(site_name="a", crm_value_id="1", day=date(2026, 11, 3), position_key="1|x", position_name="x")


def test_draft_skipped_defaults_empty_and_old_json_loads():
    from src.models import SkippedItem

    d = Draft(draft_id="a", site_id="s", day=date(2026, 11, 3))
    assert d.skipped == []
    old = d.model_dump(mode="json")
    old.pop("skipped")
    assert Draft.model_validate(old).skipped == []
    d.skipped.append(SkippedItem(source_text="бетон 5 кубов", reason="нет в смете"))
    assert Draft.model_validate(d.model_dump(mode="json")).skipped[0].source_text == "бетон 5 кубов"


# --- Оконные заказы ---


def make_order_item(**kwargs):
    from src.models import OrderItem

    kwargs.setdefault("item_id", "i1")
    return OrderItem(**kwargs)


def test_order_item_missing_values_stay_none_without_guesses():
    item = make_order_item()
    assert item.product_type is None  # не подменяется на «Окно»
    assert item.quantity is None  # не подставляется 1
    assert item.width_mm is None and item.height_mm is None


@pytest.mark.parametrize("field", ["width_mm", "height_mm", "quantity"])
@pytest.mark.parametrize("value", [0, -1])
def test_order_item_rejects_non_positive_numbers(field, value):
    with pytest.raises(ValidationError):
        make_order_item(**{field: value})


def test_order_item_rejects_fractional_quantity():
    with pytest.raises(ValidationError):
        make_order_item(quantity=2.5)


def test_order_item_accepts_integral_float_quantity():
    assert make_order_item(quantity=2.0).quantity == 2


def test_order_item_forbids_unknown_keys():
    with pytest.raises(ValidationError):
        make_order_item(width_sm=100)


def test_order_draft_version_starts_at_one():
    from src.models import OrderDraft

    OrderDraft(draft_id="d1")
    with pytest.raises(ValidationError):
        OrderDraft(draft_id="d1", version=0)


def test_order_requires_at_least_one_item():
    from datetime import datetime

    from src.models import Order

    with pytest.raises(ValidationError):
        Order(
            order_id="A-1",
            created_at=datetime(2026, 11, 24, 12, 0),
            telegram_user_id=7,
            customer_name="Павел",
            phone="+375 (29) 000-00-21",
            items=[],
        )


def test_order_rejects_unknown_status():
    from datetime import datetime

    from src.models import Order

    with pytest.raises(ValidationError):
        Order(
            order_id="A-1",
            created_at=datetime(2026, 11, 24, 12, 0),
            telegram_user_id=7,
            customer_name="Павел",
            phone="+375 (29) 000-00-21",
            items=[make_order_item(product_type="Окно", width_mm=1, height_mm=1, quantity=1)],
            status="Оплачен",
        )


def test_order_default_status_is_new():
    from datetime import datetime

    from src.models import ORDER_STATUSES, Order

    order = Order(
        order_id="A-1",
        created_at=datetime(2026, 11, 24, 12, 0),
        telegram_user_id=7,
        customer_name="Павел",
        phone="+375 (29) 000-00-21",
        items=[make_order_item(product_type="Окно", width_mm=1, height_mm=1, quantity=1)],
    )
    assert order.status == "Новый"
    assert ORDER_STATUSES == ("Новый", "В работе", "Готов", "Отменён")


def test_session_round_trip_keeps_order_draft_and_history():
    from src.models import CustomerContact, OrderDraft

    draft = OrderDraft(
        draft_id="d1",
        items=[make_order_item(product_type="Окно", width_mm=1000, height_mm=1200, quantity=2)],
        contact=CustomerContact(name="Павел"),
    )
    s = ChatSession(
        chat_id=7,
        order_draft=draft,
        telegram_user_id=42,
        history=[{"user": "окно 1000х1200", "bot": "какой телефон?"}],
    )
    restored = ChatSession.model_validate_json(s.model_dump_json())
    assert restored == s
    assert restored.order_draft.items[0].width_mm == 1000
    assert restored.telegram_user_id == 42
    assert restored.history == s.history


def test_session_without_new_fields_still_loads():
    old = ChatSession(chat_id=7).model_dump(mode="json")
    old.pop("order_draft")
    old.pop("telegram_user_id")
    restored = ChatSession.model_validate(old)
    assert restored.order_draft is None and restored.telegram_user_id is None
