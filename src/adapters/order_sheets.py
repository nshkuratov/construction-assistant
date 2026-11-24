"""Хранилище заказов в Google Таблице: одна вкладка «Заказы», одна строка на заказ.

Раскладка фиксирована (``ORDER_HEADERS`` из ``src/domain/orders.py``); весь разбор и
форматирование значений — в домене, здесь только ввод-вывод. Подключение, повторы и перевод
ошибок Google переиспользуются из ``src/adapters/sheets.py``. Модели этот интерфейс не
доступен: никакой записи произвольных ячеек, только типизированные операции с заказами.
"""

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from src.adapters.sheets import call_with_retry, connect, quote_tab
from src.domain.orders import ORDER_HEADERS, ORDERS_TAB, format_items_block, parse_items_block
from src.interfaces.errors import SheetsError
from src.models import ORDER_STATUSES, Order

logger = logging.getLogger(__name__)


def order_to_row(order: Order) -> list:
    """Строка таблицы из заказа. Порядок столбцов — строго ``ORDER_HEADERS``."""
    return [
        order.order_id,
        order.created_at.isoformat(),
        order.telegram_user_id,
        order.customer_name,
        order.phone,
        order.email or "",
        format_items_block(order.items),
        order.status,
    ]


def row_to_order(row: list) -> Order:
    """Заказ из строки таблицы.

    Неизвестный статус не подменяется на «Новый»: он сохраняется как есть (запись идёт через
    ``model_construct``), чтобы вызывающий код запретил изменение такого заказа. О повреждённой
    строке — ``SheetsError``: ошибка чтения не должна выглядеть как «заказов нет».
    """
    cells = [str(c) for c in list(row) + [""] * (len(ORDER_HEADERS) - len(row))]
    order_id, created, uid, name, phone, email, items_text, status = cells[: len(ORDER_HEADERS)]
    try:
        fields = {
            "order_id": order_id,
            "created_at": datetime.fromisoformat(created),
            "telegram_user_id": int(uid),
            "customer_name": name,
            "phone": phone,
            "email": email or None,
            "items": parse_items_block(items_text),
        }
    except (ValueError, TypeError) as exc:
        raise SheetsError(f"Строка заказа {order_id!r} повреждена: {exc}") from exc
    if status in ORDER_STATUSES:
        return Order(status=status, **fields)
    logger.warning("Order %s has unknown status %r; treating as read-only", order_id, status)
    return Order.model_construct(status=status, **fields)


class GoogleOrderRepository:
    """``OrderRepository`` поверх gspread ``Spreadsheet``. С ``Spreadsheet`` говорит через
    ``fetch_sheet_metadata``, ``values_batch_get``, ``values_batch_update``, ``values_append``
    и ``batch_update``, поэтому в тестах заменяется фейком в том же процессе."""

    def __init__(self, spreadsheet: Any, sleep: Callable[[float], None] = time.sleep):
        self._ss = spreadsheet
        self._sleep = sleep

    def _with_retry(self, attempt):
        return call_with_retry(attempt, self._sleep)

    def _read_grid(self) -> list[list]:
        resp = self._with_retry(lambda: self._ss.values_batch_get([quote_tab(ORDERS_TAB)]))
        return resp["valueRanges"][0].get("values", [])

    @staticmethod
    def _require_headers(grid: list[list]) -> None:
        if not grid or tuple(str(c) for c in grid[0][: len(ORDER_HEADERS)]) != ORDER_HEADERS:
            raise SheetsError(
                f"Вкладка «{ORDERS_TAB}» не подготовлена: заголовки не совпадают с ожидаемыми. "
                "Ничего не записано."
            )

    def _write_headers(self) -> None:
        body = {
            "valueInputOption": "RAW",
            "data": [{"range": f"{quote_tab(ORDERS_TAB)}!A1:H1", "values": [list(ORDER_HEADERS)]}],
        }
        self._with_retry(lambda: self._ss.values_batch_update(body))

    def ensure_ready(self) -> None:
        meta = self._with_retry(self._ss.fetch_sheet_metadata)
        titles = {s["properties"]["title"] for s in meta["sheets"]}
        if ORDERS_TAB not in titles:
            self._with_retry(
                lambda: self._ss.batch_update({"requests": [{"addSheet": {"properties": {"title": ORDERS_TAB}}}]})
            )
            self._write_headers()
            return
        grid = self._read_grid()
        if not grid or not any(str(c).strip() for c in grid[0]):
            self._write_headers()  # пустая вкладка: только заголовки, существующие строки не трогаем
            return
        self._require_headers(grid)

    def create_order(self, order: Order) -> Order:
        def attempt() -> Order:
            grid = self._read_grid()
            self._require_headers(grid)
            for row in grid[1:]:
                if row and str(row[0]) == order.order_id:
                    return row_to_order(row)  # уже записан: повтор после сбоя не создаёт дубль
            self._ss.values_append(
                quote_tab(ORDERS_TAB),
                params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                body={"values": [order_to_row(order)]},
            )
            return order

        return self._with_retry(attempt)

    def list_orders(self, telegram_user_id: int) -> list[Order]:
        grid = self._read_grid()
        self._require_headers(grid)
        orders = []
        for row in grid[1:]:
            if not row or not str(row[0]).strip():
                continue
            order = row_to_order(row)
            if order.telegram_user_id == telegram_user_id:
                orders.append(order)
        return orders

    def get_order(self, order_id: str, telegram_user_id: int) -> Order | None:
        for order in self.list_orders(telegram_user_id):
            if order.order_id == order_id:
                return order
        return None

    def get_status(self, order_id: str, telegram_user_id: int) -> str | None:
        order = self.get_order(order_id, telegram_user_id)
        return order.status if order is not None else None


def make_google_order_repository(service_account_file: str, spreadsheet_id: str) -> GoogleOrderRepository:
    return GoogleOrderRepository(connect(service_account_file, spreadsheet_id))
