"""Реестр инструментов, заранее заполненный ВСЕМИ именами активного набора оконного бота.

``TOOL_PHASES`` — единый список имён инструментов (все без ограничений, значение ``None``; имя
оставлено, чтобы тест инвариантов и обёртки сохраняли один импорт). Каждый модуль-обёртка привязывает
через ``register_tool`` только свои обработчики, поэтому этот словарь никто не правит. Тест инвариантов
проверяет, что заготовка один в один совпадает с зарегистрированными обработчиками.

Строительные инструменты (``find_positions``, ``select_site`` и т.п.) из активного набора исключены:
их код остаётся в ``wrappers/catalog_tools.py`` до очистки, но реестр, сервер и CLI их не регистрируют.
Создания заказа и смены статуса среди инструментов нет и быть не может — заказ создаёт только сервис
подтверждённой записи.
"""

TOOL_REGISTRY: dict[str, object] = {}

TOOL_PHASES: dict[str, str | None] = {
    "ping": None,
    "get_session": None,
    "propose_draft": None,
    "update_draft": None,
    "ask_question": None,
    "list_my_orders": None,
    "get_my_order": None,
    "send_order_form": None,
    "report_friction": None,
    "finish_turn": None,
}


def register_tool(name: str, handler) -> None:
    TOOL_REGISTRY[name] = handler
