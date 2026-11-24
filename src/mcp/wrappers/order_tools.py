"""Чтение своих заказов через ``OrderRepository``.

Владелец (``telegram_user_id``) берётся из сессии, которую бот заполнил из
``Update.effective_user.id``; инструменты не принимают идентификатор владельца аргументом,
поэтому модель не может запросить чужие заказы. Создания заказа и смены статуса здесь нет
и быть не может — заказ создаёт только сервис подтверждённой записи.
"""

from src.mcp.errors import ToolError
from src.mcp.registry import register_tool
from src.mcp.wrappers.session_tools import open_store
from src.models import ChatSession


def _order_repository():
    """Репозиторий заказов по конфигурации процесса (``SHEETS_BACKEND``). Импорт ленивый,
    чтобы обёртки не тянули адаптеры хранилищ при загрузке."""
    from src.adapters.factory_orders import make_order_repository

    return make_order_repository()


def _owner_id(session: ChatSession) -> int:
    if session.telegram_user_id is None:
        raise ToolError("no_owner", "the session has no telegram_user_id: orders are unavailable")
    return session.telegram_user_id


def list_my_orders(_params: dict) -> dict:
    store = open_store()
    session = store.load_session()
    orders = _order_repository().list_orders(_owner_id(session))
    return {"orders": orders}


def get_my_order(params: dict) -> dict:
    store = open_store()
    session = store.load_session()
    order = _order_repository().get_order(params["order_id"], _owner_id(session))
    if order is None:
        raise ToolError("not_found", f"no order {params['order_id']!r} for this customer")
    return {"order": order}


for _name, _handler in {
    "list_my_orders": list_my_orders,
    "get_my_order": get_my_order,
}.items():
    register_tool(_name, _handler)
