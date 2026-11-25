"""Выбирает репозиторий заказов по ``Config.SHEETS_BACKEND``.

``google`` — вкладка «Заказы» таблицы ``GOOGLE_ORDERS_SHEET_ID`` (тестовая таблица, отдельная
от строительной); ``fixture`` — фейк в памяти с тем же контрактом для офлайн-разработки.

Fixture-репозиторий — ОДИН на процесс: бот и MCP-инструменты (``list_my_orders``), вызванные
движком в том же процессе, видят одни и те же заказы. В боевом запуске MCP-процесс отдельный,
поэтому там fixture по-прежнему пуст — офлайн-разработка ведётся через ``FakeEngine`` в процессе
бота. Тесты сбрасывают кэш через ``reset_order_repository_cache``.
"""

from src.adapters.order_sheets import GoogleOrderRepository
from src.adapters.sheets import connect
from src.config import Config
from src.interfaces.errors import SheetsError
from src.interfaces.fakes import FakeOrderRepository
from src.interfaces.orders import OrderRepository

_fixture_repo: FakeOrderRepository | None = None


def reset_order_repository_cache() -> None:
    global _fixture_repo
    _fixture_repo = None


def make_order_repository() -> OrderRepository:
    global _fixture_repo
    backend = Config.SHEETS_BACKEND.strip().lower()
    if backend == "google":
        return GoogleOrderRepository(connect(Config.GOOGLE_SERVICE_ACCOUNT_FILE, Config.GOOGLE_ORDERS_SHEET_ID))
    if backend == "fixture":
        if _fixture_repo is None:
            _fixture_repo = FakeOrderRepository()
        return _fixture_repo
    raise SheetsError(f"Неизвестный SHEETS_BACKEND={Config.SHEETS_BACKEND!r}: нужен google или fixture.")
