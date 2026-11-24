"""Сервер FastMCP: один типизированный инструмент на каждое зарегистрированное имя, все вызываются в
том же процессе через ``cli.dispatch`` под одной блокировкой (вызовы в процессе сервера идут по
очереди, поэтому у файла сессии чата один писатель). Каждый вызов учитывается в ``MCP_MAX_TOOL_CALLS_PER_RUN``.

Активный набор — инструменты оконного бота. Среди них нет создания заказа, смены статуса и записи
произвольных ячеек: заказ создаёт только сервис подтверждённой записи в процессе бота.
"""

import asyncio
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError as FastMcpToolError

from src.config import Config
from src.mcp import schemas as s
from src.mcp.cli import dispatch
from src.mcp.errors import CIRCUIT_BREAKER, UNKNOWN_TOOL, VALIDATION, error_envelope
from src.mcp.registry import TOOL_REGISTRY


class _EnvelopeMCP(FastMCP):
    """FastMCP отклоняет неверный вызов (нет аргумента или он не того типа) своим текстом ошибки до
    запуска нашего обработчика. Приводим её к единому конверту, чтобы харнесс видел одну форму ошибки."""

    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except FastMcpToolError as e:
            if name not in TOOL_REGISTRY:
                return error_envelope(UNKNOWN_TOOL, f"Unknown tool: {name}")
            return error_envelope(VALIDATION, str(e))


server = _EnvelopeMCP("construction-assistant")

_lock = asyncio.Lock()
_call_count = 0


def reset_tool_call_count() -> None:
    global _call_count
    _call_count = 0


async def call_tool(tool: str, params: dict) -> dict:
    """Последовательный вызов с ограничением числа вызовов. Всегда возвращает конверт."""
    global _call_count
    async with _lock:
        if _call_count >= Config.MCP_MAX_TOOL_CALLS_PER_RUN:
            return error_envelope(CIRCUIT_BREAKER, f"Tool call limit reached ({Config.MCP_MAX_TOOL_CALLS_PER_RUN})")
        _call_count += 1
        return await asyncio.to_thread(dispatch, tool, params)


@server.tool()
async def ping() -> dict:
    """Проверка работоспособности."""
    return await call_tool("ping", {})


@server.tool()
async def get_session() -> dict:
    """Текущее состояние чата: черновик заказа с item_id, недостающие поля (вычислены Python), история."""
    return await call_tool("get_session", {})


@server.tool()
async def propose_draft(items: list[s.ItemArgs], contact: s.ContactArgs | None = None) -> dict:
    """Создаёт или полностью заменяет черновик заказа из первой заявки. Никогда не создаёт заказ.

    Передавайте сырые значения из сообщения клиента; нормализацию и ``missing_fields`` считает Python.
    """
    return await call_tool(
        "propose_draft",
        {
            "items": [item.model_dump() for item in items],
            "contact": contact.model_dump() if contact is not None else None,
        },
    )


@server.tool()
async def update_draft(expected_version: int, ops: list[s.UpdateDraftOp]) -> dict:
    """Применяет явные операции к черновику по актуальной версии из ``get_session``.

    Пропуск изделия в операциях его не удаляет; неупомянутые контакты сохраняются.
    """
    return await call_tool(
        "update_draft",
        {"expected_version": expected_version, "ops": [op.model_dump() for op in ops]},
    )


@server.tool()
async def ask_question(question: str, source_text: str = "") -> dict:
    """Сохраняет уточняющий вопрос клиенту."""
    return await call_tool("ask_question", {"question": question, "source_text": source_text})


@server.tool()
async def list_my_orders() -> dict:
    """Заказы текущего клиента. Владелец берётся из сессии, а не из аргументов."""
    return await call_tool("list_my_orders", {})


@server.tool()
async def get_my_order(order_id: str) -> dict:
    """Один заказ текущего клиента по номеру. Чужой и несуществующий номер неотличимы."""
    return await call_tool("get_my_order", {"order_id": order_id})


@server.tool()
async def send_order_form() -> dict:
    """Готовит для клиента подсказку с примером формата заявки."""
    return await call_tool("send_order_form", {})


@server.tool()
async def report_friction(summary: str, details: str | None = None) -> dict:
    """Оставляет технический отзыв для разработчика поддержки. Без персональных данных."""
    return await call_tool("report_friction", {"summary": summary, "details": details})


@server.tool()
async def finish_turn(outcome: Literal["draft", "question", "answer", "form", "error"], message: str = "") -> dict:
    """Завершает ход ОДНИМ исходом."""
    return await call_tool("finish_turn", {"outcome": outcome, "message": message})
