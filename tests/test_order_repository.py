"""GoogleOrderRepository против фейка gspread Spreadsheet и контрактные проверки обоих бэкендов."""

import re
from datetime import datetime

import pytest
from gspread.exceptions import APIError

from src.adapters.factory_orders import make_order_repository
from src.adapters.order_sheets import GoogleOrderRepository, order_to_row, row_to_order
from src.config import Config
from src.domain.orders import ORDER_HEADERS, ORDERS_TAB, format_items_block, now_in_tz
from src.interfaces.errors import SheetsError
from src.interfaces.fakes import FakeOrderRepository
from src.models import Order, OrderItem


class _Resp:
    def __init__(self, code: int):
        self.code = code

    def json(self):
        return {"error": {"code": self.code, "message": "boom", "status": "X"}}


def api_error(code: int) -> APIError:
    return APIError(_Resp(code))


class FakeOrdersSpreadsheet:
    """Минимальный gspread Spreadsheet для репозитория заказов: метаданные, чтение,
    запись заголовков, append и addSheet; умеет падать по плану до/после применения."""

    id = "ORDERS"

    def __init__(self, tabs: dict[str, list[list]] | None = None):
        self.tabs: dict[str, list[list]] = tabs or {}
        self.fail_plan: list[tuple[str, int, bool]] = []  # (метод, код http, after_apply)
        self.append_calls = 0

    def _maybe_fail(self, method: str, apply):
        for i, (m, code, after) in enumerate(self.fail_plan):
            if m == method:
                del self.fail_plan[i]
                if after:
                    apply()
                raise api_error(code)
        apply()

    @staticmethod
    def _tab_of(rng: str) -> str:
        return re.match(r"'((?:[^']|'')*)'", rng)[1].replace("''", "'")

    def fetch_sheet_metadata(self):
        result = {"sheets": [{"properties": {"title": t, "sheetId": 100 + i}} for i, t in enumerate(self.tabs)]}
        out: dict = {}
        self._maybe_fail("fetch_sheet_metadata", lambda: out.update(result))
        return out

    def values_batch_get(self, ranges, params=None):
        out: dict = {}

        def apply():
            value_ranges = []
            for rng in ranges:
                grid = self.tabs.get(self._tab_of(rng))
                if grid is None:
                    raise api_error(400)
                value_ranges.append({"values": [list(r) for r in grid]} if grid else {})
            out["valueRanges"] = value_ranges

        self._maybe_fail("values_batch_get", apply)
        return out

    def values_batch_update(self, body):
        def apply():
            for item in body["data"]:
                tab = self._tab_of(item["range"])
                grid = self.tabs.setdefault(tab, [])
                values = [list(r) for r in item["values"]]
                if grid:
                    grid[0] = values[0]
                else:
                    grid.append(values[0])

        self._maybe_fail("values_batch_update", apply)
        return {}

    def values_append(self, rng, params=None, body=None):
        def apply():
            self.append_calls += 1
            self.tabs.setdefault(self._tab_of(rng), []).extend([list(r) for r in body["values"]])

        self._maybe_fail("values_append", apply)
        return {}

    def batch_update(self, body):
        def apply():
            for req in body["requests"]:
                if "addSheet" in req:
                    self.tabs[req["addSheet"]["properties"]["title"]] = []

        self._maybe_fail("batch_update", apply)
        return {}


def make_order(order_id="A-0001", uid=42, name="Павел", phone="+375 (29) 000-00-21", **kwargs) -> Order:
    kwargs.setdefault(
        "items",
        [
            OrderItem(item_id="i1", product_type="Окно", width_mm=500, height_mm=500, quantity=2),
            OrderItem(item_id="i2", product_type="Дверь балконная", width_mm=1000, height_mm=2000, quantity=1),
        ],
    )
    return Order(
        order_id=order_id,
        created_at=kwargs.pop("created_at", now_in_tz("Europe/Minsk")),
        telegram_user_id=uid,
        customer_name=name,
        phone=phone,
        email=kwargs.pop("email", None),
        items=kwargs.pop("items"),
        **kwargs,
    )


@pytest.fixture
def ss():
    return FakeOrdersSpreadsheet()


@pytest.fixture
def repo(ss):
    return GoogleOrderRepository(ss, sleep=lambda _s: None)


# --- Подготовка вкладки ---


def test_empty_sheet_gets_exact_headers_once(repo, ss):
    repo.ensure_ready()
    assert ss.tabs[ORDERS_TAB] == [list(ORDER_HEADERS)]
    repo.ensure_ready()  # повторная инициализация ничего не меняет
    assert ss.tabs[ORDERS_TAB] == [list(ORDER_HEADERS)]


def test_ensure_ready_keeps_existing_orders(repo, ss):
    repo.ensure_ready()
    repo.create_order(make_order())
    before = [list(r) for r in ss.tabs[ORDERS_TAB]]
    repo.ensure_ready()
    assert ss.tabs[ORDERS_TAB] == before


def test_wrong_headers_refuse_any_write(repo, ss):
    ss.tabs[ORDERS_TAB] = [["Номер", "Когда", "Кто"]]
    with pytest.raises(SheetsError, match="заголовки"):
        repo.ensure_ready()
    with pytest.raises(SheetsError, match="Ничего не записано"):
        repo.create_order(make_order())
    assert ss.append_calls == 0  # запись отклонена до обращения на добавление
    assert ss.tabs[ORDERS_TAB] == [["Номер", "Когда", "Кто"]]


# --- Создание заказа ---


def test_order_with_several_items_is_exactly_one_row(repo, ss):
    repo.ensure_ready()
    created_at = now_in_tz("Europe/Minsk")
    order = make_order(created_at=created_at, email="pavel@example.com")
    repo.create_order(order)
    grid = ss.tabs[ORDERS_TAB]
    assert len(grid) == 2  # заголовок + одна строка
    row = [str(c) for c in grid[1]]
    assert row[0] == "A-0001"
    assert row[1] == created_at.isoformat()  # дата с учётом часового пояса, как отдал Python
    assert row[2] == "42"
    assert row[3] == "Павел"
    assert row[4] == "+375 (29) 000-00-21"
    assert row[5] == "pavel@example.com"
    assert row[6] == (
        "1. Окно — 500 × 500 мм — 2 шт.\n2. Дверь балконная — 1000 × 2000 мм — 1 шт."
    )
    assert row[7] == "Новый"  # начальный статус всегда «Новый»


def test_repeat_create_returns_existing_without_new_row(repo, ss):
    repo.ensure_ready()
    first = repo.create_order(make_order())
    again = repo.create_order(make_order(name="Другое имя"))  # тот же order_id
    assert again == first
    assert len(ss.tabs[ORDERS_TAB]) == 2
    assert ss.append_calls == 1


def test_failure_after_append_does_not_duplicate_on_retry(repo, ss):
    repo.ensure_ready()
    ss.fail_plan = [("values_append", 503, True)]  # строка записана, ответ потерян
    order = repo.create_order(make_order())
    assert order.order_id == "A-0001"
    assert len(ss.tabs[ORDERS_TAB]) == 2  # повтор нашёл номер и не добавил строку
    assert ss.append_calls == 1


def test_failure_before_append_leaves_sheet_untouched(repo, ss):
    repo.ensure_ready()
    ss.fail_plan = [("values_append", 503, False)] * 4  # первая попытка + все повторы
    with pytest.raises(SheetsError, match="недоступны"):
        repo.create_order(make_order())
    assert len(ss.tabs[ORDERS_TAB]) == 1  # только заголовок
    repo.create_order(make_order())  # успешный повтор
    assert len(ss.tabs[ORDERS_TAB]) == 2


def test_429_is_retried_403_is_not(repo, ss):
    repo.ensure_ready()
    ss.fail_plan = [("values_append", 429, False)]
    repo.create_order(make_order())
    assert ss.append_calls == 1
    ss.fail_plan = [("values_append", 403, False)]
    with pytest.raises(SheetsError, match="права редактора"):
        repo.create_order(make_order(order_id="A-0002"))
    assert ss.append_calls == 1  # 403 не повторялся


def test_404_and_persistent_5xx_are_translated(repo, ss):
    ss.fail_plan = [("fetch_sheet_metadata", 404, False)]
    with pytest.raises(SheetsError, match="не найдена"):
        repo.ensure_ready()
    ss.fail_plan = [("values_batch_get", 503, False)] * 10
    with pytest.raises(SheetsError, match="недоступны"):
        repo.list_orders(42)


# --- Чтение и разграничение владельцев ---


def _fill_two_users(repo):
    repo.ensure_ready()
    repo.create_order(make_order(order_id="A-0001", uid=1, name="Анна"))
    repo.create_order(make_order(order_id="A-0002", uid=2, name="Борис"))
    repo.create_order(make_order(order_id="A-0003", uid=1, name="Анна"))


def test_user_sees_only_own_orders(repo):
    _fill_two_users(repo)
    assert [o.order_id for o in repo.list_orders(1)] == ["A-0001", "A-0003"]
    assert [o.order_id for o in repo.list_orders(2)] == ["A-0002"]
    assert repo.list_orders(999) == []


def test_foreign_and_unknown_order_ids_are_indistinguishable(repo):
    _fill_two_users(repo)
    assert repo.get_order("A-0002", 1) is None  # чужой заказ
    assert repo.get_order("A-9999", 1) is None  # несуществующий — та же форма ответа
    assert repo.get_status("A-0002", 1) is None
    own = repo.get_order("A-0001", 1)
    assert own is not None and own.customer_name == "Анна"
    assert repo.get_status("A-0001", 1) == "Новый"


def test_order_round_trips_through_the_row(repo):
    repo.ensure_ready()
    order = make_order()
    stored = repo.create_order(order)
    loaded = repo.get_order(order.order_id, order.telegram_user_id)
    assert loaded == order == stored
    assert [i.product_type for i in loaded.items] == ["Окно", "Дверь балконная"]


def test_unknown_status_is_preserved_and_never_new(repo, ss, caplog):
    repo.ensure_ready()
    repo.create_order(make_order())
    ss.tabs[ORDERS_TAB][1][7] = "В архиве"  # менеджер вписал неизвестный статус
    order = repo.get_order("A-0001", 42)
    assert order.status == "В архиве" and order.status != "Новый"
    warnings = [r for r in caplog.records if "unknown status" in r.message]
    assert warnings and "A-0001" in warnings[0].message
    assert "Павел" not in warnings[0].message  # без персональных данных


def test_manual_status_change_is_visible_on_next_read(repo, ss):
    repo.ensure_ready()
    repo.create_order(make_order())
    assert repo.get_status("A-0001", 42) == "Новый"
    ss.tabs[ORDERS_TAB][1][7] = "В работе"  # менеджер поменял статус в таблице
    assert repo.get_status("A-0001", 42) == "В работе"
    assert repo.list_orders(42)[0].status == "В работе"


def test_fake_status_change_is_visible_on_next_read():
    repo = FakeOrderRepository()
    repo.create_order(make_order())
    repo.orders[0].status = "Готов"  # чтение всегда свежее, без перезапуска
    assert repo.get_status("A-0001", 42) == "Готов"
    assert repo.list_orders(42)[0].status == "Готов"


def test_broken_row_is_a_typed_error_not_empty_list(repo, ss):
    repo.ensure_ready()
    repo.create_order(make_order())
    ss.tabs[ORDERS_TAB][1][6] = "мусор вместо состава"
    with pytest.raises(SheetsError, match="повреждена"):
        repo.list_orders(42)


# --- Сериализация строки ---


def test_row_round_trip_preserves_order():
    order = make_order(email="a@b.c")
    assert row_to_order(order_to_row(order)) == order


def test_row_round_trip_without_optional_email():
    order = make_order()
    restored = row_to_order(order_to_row(order))
    assert restored.email is None


# --- Фейк и фабрика ---


def _contract_scenario(repo):
    """Одинаковый сценарий для обоих бэкендов; возвращает наблюдаемые результаты."""
    fixed = datetime(2026, 11, 24, 12, 0)
    repo.ensure_ready()
    first = repo.create_order(make_order(order_id="A-0001", uid=1, name="Анна", created_at=fixed))
    again = repo.create_order(make_order(order_id="A-0001", uid=1, name="Анна", created_at=fixed))
    repo.create_order(make_order(order_id="A-0002", uid=2, name="Борис", created_at=fixed))
    return {
        "first": first,
        "repeat_is_same": again == first,
        "own": [o.order_id for o in repo.list_orders(1)],
        "foreign": repo.get_order("A-0002", 1),
        "unknown": repo.get_order("A-9999", 1),
        "status": repo.get_status("A-0001", 1),
    }


def test_fake_and_google_have_the_same_contract(ss):
    google = _contract_scenario(GoogleOrderRepository(ss, sleep=lambda _s: None))
    fake = _contract_scenario(FakeOrderRepository())
    assert google == fake


def test_factory_dispatch(monkeypatch):
    monkeypatch.setattr(Config, "SHEETS_BACKEND", "fixture")
    assert isinstance(make_order_repository(), FakeOrderRepository)
    monkeypatch.setattr(Config, "SHEETS_BACKEND", "google")
    monkeypatch.setattr(Config, "GOOGLE_SERVICE_ACCOUNT_FILE", "")
    monkeypatch.setattr(Config, "GOOGLE_ORDERS_SHEET_ID", "")
    with pytest.raises(SheetsError):
        make_order_repository()
    monkeypatch.setattr(Config, "SHEETS_BACKEND", "nope")
    with pytest.raises(SheetsError, match="SHEETS_BACKEND"):
        make_order_repository()


def test_datetime_with_timezone_survives_storage(repo):
    repo.ensure_ready()
    created = datetime(2026, 11, 24, 15, 30, tzinfo=now_in_tz("Europe/Minsk").tzinfo)
    repo.create_order(make_order(created_at=created))
    loaded = repo.get_order("A-0001", 42)
    assert loaded.created_at == created
    assert loaded.created_at.utcoffset() == created.utcoffset()


def test_items_block_used_for_storage_matches_domain_format(repo, ss):
    repo.ensure_ready()
    order = make_order()
    repo.create_order(order)
    assert ss.tabs[ORDERS_TAB][1][6] == format_items_block(order.items)
