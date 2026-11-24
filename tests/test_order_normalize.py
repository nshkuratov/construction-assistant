import pytest

from src.domain.orders import (
    draft_ready,
    format_item,
    format_items_block,
    missing_fields,
    normalize_name,
    normalize_phone,
    normalize_quantity,
    parse_dimension_mm,
    parse_size_pair,
)
from src.models import CustomerContact, OrderDraft, OrderItem


def make_item(**kwargs) -> OrderItem:
    kwargs.setdefault("item_id", "i1")
    return OrderItem(**kwargs)


def make_draft(items=None, contact=None) -> OrderDraft:
    return OrderDraft(
        draft_id="d1",
        items=items if items is not None else [],
        contact=contact or CustomerContact(),
    )


# --- Размеры ---


@pytest.mark.parametrize(
    "text",
    ["1000х1200", "1000x1200", "1000×1200", "1000 на 1200", " 1000  х  1200 ", "1000х1200 мм"],
)
def test_size_pair_separators_are_millimetres_by_default(text):
    assert parse_size_pair(text) == (1000, 1200)


def test_size_pair_centimetres_are_converted_to_mm():
    assert parse_size_pair("70 на 210 см") == (700, 2100)


def test_size_pair_metres_and_decimal_comma():
    assert parse_size_pair("2 на 1,5 м") == (2000, 1500)
    assert parse_size_pair("70,5 на 210 см") == (705, 2100)


def test_size_pair_without_match_stays_empty():
    assert parse_size_pair("окно побольше") == (None, None)
    assert parse_size_pair(None) == (None, None)
    assert parse_size_pair("") == (None, None)


@pytest.mark.parametrize("text", ["0х100", "100х0", "0 на 0 см"])
def test_non_positive_sizes_are_rejected(text):
    with pytest.raises(ValueError):
        parse_size_pair(text)


def test_size_that_is_not_whole_millimetres_is_rejected():
    with pytest.raises(ValueError):
        parse_size_pair("1,005 на 2 см")


def test_single_dimension_for_corrections():
    assert parse_dimension_mm("1100") == 1100
    assert parse_dimension_mm("110 см") == 1100
    assert parse_dimension_mm(1100) == 1100
    assert parse_dimension_mm(None) is None
    with pytest.raises(ValueError):
        parse_dimension_mm("0")


# --- Количество ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [("2 шт", 2), ("2 шт.", 2), ("3", 3), (2, 2), (2.0, 2), ("одна", 1), ("одно", 1), ("две", 2), ("пять", 5)],
)
def test_quantity_normalization(value, expected):
    assert normalize_quantity(value) == expected


def test_missing_quantity_stays_none_and_is_not_guessed():
    assert normalize_quantity(None) is None
    assert normalize_quantity("") is None
    assert normalize_quantity("  ") is None


@pytest.mark.parametrize("value", ["0", "-1", 0, -2, 2.5, "2,5", "полтора", "много"])
def test_bad_quantities_are_rejected(value):
    with pytest.raises(ValueError):
        normalize_quantity(value)


# --- Телефон ---


@pytest.mark.parametrize(
    "text",
    ["+375 29 000-00-21", "375290000021", "+375(29)000-00-21", " 375 29 000 00 21 "],
)
def test_belarusian_phone_with_country_code(text):
    assert normalize_phone(text) == "+375 (29) 000-00-21"


def test_belarusian_phone_with_80_prefix():
    assert normalize_phone("80290000022") == "+375 (29) 000-00-22"
    assert normalize_phone("8 029 000-00-22") == "+375 (29) 000-00-22"


def test_incomplete_phone_is_not_padded_or_prefixed():
    assert normalize_phone("29 000-00") == "2900000"
    assert normalize_phone("+375 29 000") == "+37529000"


def test_unsupported_phone_keeps_digits_without_invented_mask():
    assert normalize_phone("+7 900 123-45-67") == "+79001234567"
    assert normalize_phone("9001234567") == "9001234567"


def test_empty_phone_is_none():
    assert normalize_phone(None) is None
    assert normalize_phone("") is None
    assert normalize_phone("тел") is None


# --- Имя ---


def test_name_is_capitalized_and_cleaned():
    assert normalize_name("анна") == "Анна"
    assert normalize_name(" Павел ") == "Павел"
    assert normalize_name("павел  иванов") == "Павел Иванов"
    assert normalize_name(None) is None
    assert normalize_name("   ") is None


# --- Представление изделия ---


def test_format_item_complete():
    item = make_item(product_type="Окно", width_mm=500, height_mm=500, quantity=2)
    assert format_item(item) == "Окно — 500 × 500 мм — 2 шт."


def test_format_item_marks_missing_parts_explicitly():
    assert format_item(make_item()) == "Тип не указан — размер не указан — количество не указано"
    assert format_item(make_item(product_type="Окно", width_mm=500)) == (
        "Окно — ширина 500 мм, высота не указана — количество не указано"
    )


def test_items_block_matches_sheet_cell_format():
    items = [
        make_item(item_id="a", product_type="Окно", width_mm=500, height_mm=500, quantity=2),
        make_item(item_id="b", product_type="Окно", width_mm=1000, height_mm=1000, quantity=2),
        make_item(item_id="c", product_type="Дверь балконная", width_mm=1000, height_mm=2000, quantity=1),
    ]
    assert format_items_block(items) == (
        "1. Окно — 500 × 500 мм — 2 шт.\n"
        "2. Окно — 1000 × 1000 мм — 2 шт.\n"
        "3. Дверь балконная — 1000 × 2000 мм — 1 шт."
    )


# --- Недостающие поля и готовность ---


def test_empty_draft_misses_items_and_contacts():
    assert missing_fields(make_draft()) == ["изделия", "имя", "телефон"]
    assert not draft_ready(make_draft())


def test_missing_fields_are_computed_per_item():
    draft = make_draft(
        items=[
            make_item(item_id="a", product_type="Окно", width_mm=500, height_mm=500, quantity=2),
            make_item(item_id="b", product_type="Окно"),
        ],
        contact=CustomerContact(name="Павел", phone="+375 (29) 000-00-21"),
    )
    assert missing_fields(draft) == ["изделие 2: ширина", "изделие 2: высота", "изделие 2: количество"]
    assert not draft_ready(draft)


def test_email_is_optional_for_readiness():
    draft = make_draft(
        items=[make_item(product_type="Окно", width_mm=500, height_mm=500, quantity=2)],
        contact=CustomerContact(name="Павел", phone="+375 (29) 000-00-21"),
    )
    assert missing_fields(draft) == []
    assert draft_ready(draft)


# --- Примеры задания: точные значения ---


def test_task_example_one_normalizes_to_exact_values():
    width, height = parse_size_pair("окно 1000х1200")
    assert (width, height) == (1000, 1200)
    assert normalize_quantity("2 шт") == 2
    assert normalize_name("Павел") == "Павел"
    assert normalize_phone("+375 29 000-00-21") == "+375 (29) 000-00-21"


def test_task_example_two_normalizes_to_exact_values():
    width, height = parse_size_pair("дверь балконная 70 на 210 см")
    assert (width, height) == (700, 2100)
    assert normalize_quantity("одна") == 1
    assert normalize_phone("80290000022") == "+375 (29) 000-00-22"
    assert normalize_name("анна") == "Анна"


# --- Обратный разбор состава и часовой пояс ---


def test_items_block_round_trips_complete_items():
    from src.domain.orders import parse_items_block

    items = [
        make_item(item_id="i1", product_type="Окно", width_mm=500, height_mm=500, quantity=2),
        make_item(item_id="i2", product_type="Дверь балконная", width_mm=1000, height_mm=2000, quantity=1),
    ]
    restored = parse_items_block(format_items_block(items))
    assert restored == items


def test_items_block_round_trips_missing_parts_as_none():
    from src.domain.orders import parse_items_block

    items = [
        make_item(item_id="i1"),  # всё не указано
        make_item(item_id="i2", product_type="Окно", width_mm=500),  # только ширина
        make_item(item_id="i3", height_mm=2000, quantity=3),  # без типа, только высота
    ]
    restored = parse_items_block(format_items_block(items))
    assert restored == items
    assert restored[0].product_type is None and restored[0].quantity is None


@pytest.mark.parametrize(
    "text",
    ["", "мусор без формата", "1. Окно — непонятный размер — 2 шт.", "1. Окно — 500 × 500 мм — много"],
)
def test_items_block_rejects_unrecognized_lines(text):
    from src.domain.orders import parse_items_block

    with pytest.raises(ValueError):
        parse_items_block(text)


def test_now_in_tz_returns_aware_datetime_in_requested_zone():
    from src.domain.orders import now_in_tz

    now = now_in_tz("Europe/Minsk")
    assert now.tzinfo is not None
    assert now.utcoffset() is not None
    assert now.tzinfo.key == "Europe/Minsk"
