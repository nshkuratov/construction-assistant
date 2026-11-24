"""Детерминированная нормализация оконных заказов.

Модель извлекает данные из свободного текста, а все точные преобразования делает Python:
размеры приводятся к миллиметрам, телефоны — к виду ``+375 (29) 000-00-21``, количество —
к целому. Отсутствующие значения остаются ``None`` и никогда не додумываются: недостающие
поля вычисляются здесь по фактически заполненным данным черновика, а не берутся из ответа
модели.
"""

import re
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from src.models import CustomerContact, OrderDraft, OrderItem

# Вкладка и порядок столбцов таблицы заказов. Одна строка — один заказ.
ORDERS_TAB = "Заказы"
ORDER_HEADERS = ("Номер заказа", "Дата создания", "Telegram ID", "Имя", "Телефон", "Почта", "Заказ", "Статус")

_MM_PER_UNIT = {"мм": 1, "см": 10, "м": 1000}

# «1000х1200», «1000 x 1200», «1000×1200», «70 на 210 см». Разделитель один на пару.
_SIZE_PAIR = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(?:х|x|×|на)\s*(\d+(?:[.,]\d+)?)\s*(мм|см|м)?\b",
    re.IGNORECASE,
)
_SINGLE_DIMENSION = re.compile(r"(\d+(?:[.,]\d+)?)\s*(мм|см|м)?\b", re.IGNORECASE)

_QUANTITY_WORDS = {
    "один": 1,
    "одна": 1,
    "одно": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
}
_QUANTITY_SUFFIX = re.compile(r"\s*(?:шт\.?|штук[аи]?)\s*$", re.IGNORECASE)


def _to_mm(value: str, unit: str | None) -> int:
    """Переводит одно значение в миллиметры. Без единицы — миллиметры (правило домена)."""
    number = float(value.replace(",", "."))
    mm = number * _MM_PER_UNIT[(unit or "мм").lower()]
    if mm <= 0:
        raise ValueError(f"размер должен быть положительным: {value!r} {unit or ''}".strip())
    if not mm.is_integer():
        raise ValueError(f"размер не сводится к целым миллиметрам: {value!r} {unit or ''}".strip())
    return int(mm)


def parse_size_pair(text: str | None) -> tuple[int | None, int | None]:
    """Разбирает пару размеров в ``(ширина, высота)`` в мм.

    Понимает ``х``, ``x``, ``×``, ``на``, десятичную запятую и единицы ``мм``/``см``/``м``
    (единица относится ко всей паре). Без совпадения возвращает ``(None, None)`` —
    непонятное уточняется у клиента, а не угадывается. Неположительные и не сводящиеся
    к целым миллиметрам значения отклоняются ``ValueError``.
    """
    if not text:
        return None, None
    match = _SIZE_PAIR.search(" ".join(str(text).split()))
    if not match:
        return None, None
    width, height, unit = match.groups()
    return _to_mm(width, unit), _to_mm(height, unit)


def parse_dimension_mm(text: str | int | float | None) -> int | None:
    """Разбирает один размер в мм (для правок вида «ширина 1100»). ``None``/пусто — ``None``."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return _to_mm(str(text), None)
    match = _SINGLE_DIMENSION.search(" ".join(str(text).split()))
    if not match:
        return None
    value, unit = match.groups()
    return _to_mm(value, unit)


def normalize_quantity(value: str | int | float | None) -> int | None:
    """Приводит количество к положительному целому.

    Понимает числа и слова («одна», «две» … «десять»), отрезает «шт». ``None`` и пустая
    строка остаются ``None`` — количество по умолчанию не подставляется. Ноль, отрицательные
    и дробные значения отклоняются ``ValueError``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = _QUANTITY_SUFFIX.sub("", " ".join(value.split())).strip().lower()
        if not text:
            return None
        if text in _QUANTITY_WORDS:
            return _QUANTITY_WORDS[text]
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            raise ValueError(f"непонятное количество: {value!r}") from None
    else:
        number = float(value)
    if number <= 0 or not float(number).is_integer():
        raise ValueError(f"количество должно быть положительным целым: {value!r}")
    return int(number)


def normalize_phone(text: str | None) -> str | None:
    """Нормализует поддерживаемые белорусские номера к ``+375 (29) 000-00-21``.

    Принимаются 12 цифр с кодом ``375`` и 11 цифр с префиксом ``80``. Неполный номер не
    дополняется цифрами и кодом страны, а неподдерживаемый номер возвращается очищенным
    (только цифры и ведущий «+») без выдуманной белорусской маски.
    """
    if not text:
        return None
    raw = str(text).strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if len(digits) == 11 and digits.startswith("80"):
        digits = "375" + digits[2:]
    if len(digits) == 12 and digits.startswith("375"):
        return f"+375 ({digits[3:5]}) {digits[5:8]}-{digits[8:10]}-{digits[10:12]}"
    return "+" + digits if raw.startswith("+") else digits


def normalize_name(text: str | None) -> str | None:
    """Чистит имя: лишние пробелы, первая буква каждого слова заглавная («анна» → «Анна»)."""
    if not text:
        return None
    words = " ".join(str(text).split()).split()
    if not words:
        return None
    return " ".join(w[:1].upper() + w[1:] for w in words)


def format_item(item: OrderItem) -> str:
    """Единое человекочитаемое представление изделия: «Окно — 500 × 500 мм — 2 шт.».

    Отсутствующие части подписываются явно, а не пропускаются молча.
    """
    product = item.product_type or "Тип не указан"
    if item.width_mm is not None and item.height_mm is not None:
        size = f"{item.width_mm} × {item.height_mm} мм"
    elif item.width_mm is not None:
        size = f"ширина {item.width_mm} мм, высота не указана"
    elif item.height_mm is not None:
        size = f"высота {item.height_mm} мм, ширина не указана"
    else:
        size = "размер не указан"
    quantity = f"{item.quantity} шт." if item.quantity is not None else "количество не указано"
    return f"{product} — {size} — {quantity}"


def format_items_block(items: list[OrderItem]) -> str:
    """Многострочный состав заказа для ячейки «Заказ»: «1. Окно — 500 × 500 мм — 2 шт.»."""
    return "\n".join(f"{index}. {format_item(item)}" for index, item in enumerate(items, start=1))


_BLOCK_LINE = re.compile(r"^\s*\d+\.\s+(?P<product>.+?)\s+—\s+(?P<size>.+?)\s+—\s+(?P<qty>.+?)\s*$")
_SIZE_FULL = re.compile(r"^(\d+) × (\d+) мм$")
_SIZE_WIDTH = re.compile(r"^ширина (\d+) мм, высота не указана$")
_SIZE_HEIGHT = re.compile(r"^высота (\d+) мм, ширина не указана$")


def _parse_item_line(line: str, index: int) -> OrderItem:
    match = _BLOCK_LINE.match(line)
    if not match:
        raise ValueError(f"строка состава заказа не распознана: {line!r}")
    product = match["product"]
    size, qty = match["size"], match["qty"]
    width = height = None
    if (full := _SIZE_FULL.match(size)) is not None:
        width, height = int(full[1]), int(full[2])
    elif (w := _SIZE_WIDTH.match(size)) is not None:
        width = int(w[1])
    elif (h := _SIZE_HEIGHT.match(size)) is not None:
        height = int(h[1])
    elif size != "размер не указан":
        raise ValueError(f"размер в составе заказа не распознан: {size!r}")
    if qty == "количество не указано":
        quantity = None
    else:
        q = re.fullmatch(r"(\d+) шт\.", qty)
        if q is None:
            raise ValueError(f"количество в составе заказа не распознано: {qty!r}")
        quantity = int(q[1])
    return OrderItem(
        item_id=f"i{index}",
        product_type=None if product == "Тип не указан" else product,
        width_mm=width,
        height_mm=height,
        quantity=quantity,
    )


def parse_items_block(text: str) -> list[OrderItem]:
    """Обратное преобразование ячейки «Заказ» в изделия.

    Разбирается ровно тот формат, который пишет ``format_items_block``; нераспознанная
    строка — ``ValueError``, а не пропуск или догадка. ``item_id`` восстанавливаются
    по порядку строк (``i1``, ``i2``, …).
    """
    lines = [line for line in str(text).splitlines() if line.strip()]
    if not lines:
        raise ValueError("состав заказа пуст")
    return [_parse_item_line(line, index) for index, line in enumerate(lines, start=1)]


def now_in_tz(tz_name: str) -> datetime:
    """Текущее время в настроенном часовом поясе (``CA_TZ``) — дата создания заказа."""
    return datetime.now(ZoneInfo(tz_name))


def new_order_id(now: datetime) -> str:
    """Уникальный номер заказа: дата + случайный суффикс («20261124-A1B2C3»).

    Генерируется до первого обращения к Sheets и служит ключом идемпотентности;
    пригоден для показа клиенту и поиска менеджером.
    """
    return f"{now:%Y%m%d}-{secrets.token_hex(3).upper()}"


def _missing_item_fields(index: int, item: OrderItem) -> list[str]:
    missing = []
    if not item.product_type:
        missing.append(f"изделие {index}: тип")
    if item.width_mm is None:
        missing.append(f"изделие {index}: ширина")
    if item.height_mm is None:
        missing.append(f"изделие {index}: высота")
    if item.quantity is None:
        missing.append(f"изделие {index}: количество")
    return missing


def missing_fields(draft: OrderDraft) -> list[str]:
    """Вычисляет недостающие обязательные поля по фактическому черновику.

    Имя и телефон обязательны, почта — нет. Список от модели не принимается: источник
    истины — сами данные.
    """
    missing: list[str] = []
    if not draft.items:
        missing.append("изделия")
    for index, item in enumerate(draft.items, start=1):
        missing.extend(_missing_item_fields(index, item))
    if not draft.contact.name:
        missing.append("имя")
    if not draft.contact.phone:
        missing.append("телефон")
    return missing


def draft_ready(draft: OrderDraft) -> bool:
    """Черновик готов к сохранению: есть изделия, у каждого заполнены тип, размеры и
    количество, у контакта — имя и телефон."""
    return not missing_fields(draft)


def contact_ready(contact: CustomerContact) -> bool:
    """Минимум для сохранения заказа: имя и телефон (почта опциональна)."""
    return bool(contact.name and contact.phone)
