"""Инварианты реестра: набор имён инструментов зафиксирован, а реестр, схемы и фактические
сигнатуры сервера совпадают."""

import asyncio

import src.mcp.cli as cli  # noqa: F401  (импорт запускает блок сборки обёрток)
from src.mcp import server as mcp_server
from src.mcp.registry import TOOL_PHASES, TOOL_REGISTRY
from src.mcp.schemas import TOOL_ARGS

EXPECTED_TOOL_PHASES = {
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

# Пути, которых у модели быть не может: создание заказа, смена статуса, выбор владельца,
# запись произвольных ячеек и строительный контур.
BANNED_TOOLS = {
    "create_order",
    "set_status",
    "update_status",
    "write_cells",
    "select_site",
    "list_sites",
    "find_positions",
    "get_position",
    "get_remaining",
    "get_entries",
    "resolve_date",
    "ask_clarification",
    "send_report_form",
}


def test_seed_matches_the_frozen_tool_list():
    assert TOOL_PHASES == EXPECTED_TOOL_PHASES


def test_every_registered_tool_is_seeded_and_vice_versa():
    assert set(TOOL_REGISTRY) == set(TOOL_PHASES)


def test_every_tool_has_an_argument_schema():
    assert set(TOOL_ARGS) == set(TOOL_PHASES)


def test_no_tool_is_gated():
    assert all(phase is None for phase in TOOL_PHASES.values())


def test_banned_tools_are_not_registered():
    assert BANNED_TOOLS.isdisjoint(TOOL_PHASES)
    assert BANNED_TOOLS.isdisjoint(TOOL_REGISTRY)
    assert BANNED_TOOLS.isdisjoint(TOOL_ARGS)


def test_server_exposes_exactly_the_registry():
    tools = asyncio.run(mcp_server.server.list_tools())
    assert {t.name for t in tools} == set(TOOL_PHASES)


def test_server_signatures_match_the_schemas():
    for tool in asyncio.run(mcp_server.server.list_tools()):
        properties = set(tool.inputSchema.get("properties", {}))
        assert properties == set(TOOL_ARGS[tool.name].model_fields), tool.name


def test_ping_dispatches_to_ok():
    result = cli.dispatch("ping", {})
    assert result["ok"] is True and result["status"] == "ok" and result["timestamp"]
