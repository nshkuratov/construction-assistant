"""Выбирает репозиторий заказов по ``Config.SHEETS_BACKEND``.

``google`` — вкладка «Заказы» таблицы ``GOOGLE_ORDERS_SHEET_ID`` (тестовая таблица, отдельная
от строительной); ``fixture`` — фейк в памяти с тем же контрактом для офлайн-разработки.
"""

from src.adapters.order_sheets import GoogleOrderRepository
from src.adapters.sheets import connect
from src.config import Config
from src.interfaces.errors import SheetsError
from src.interfaces.fakes import FakeOrderRepository
from src.interfaces.orders import OrderRepository


def make_order_repository() -> OrderRepository:
    backend = Config.SHEETS_BACKEND.strip().lower()
    if backend == "google":
        return GoogleOrderRepository(connect(Config.GOOGLE_SERVICE_ACCOUNT_FILE, Config.GOOGLE_ORDERS_SHEET_ID))
    if backend == "fixture":
        return FakeOrderRepository()
    raise SheetsError(f"Неизвестный SHEETS_BACKEND={Config.SHEETS_BACKEND!r}: нужен google или fixture.")
