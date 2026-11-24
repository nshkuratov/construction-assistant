"""Строительные инструменты каталога исключены из активного реестра (этап 4): их предметные
проверки через диспетчер заменены оконными в ``test_session_tools.py``. Модуль-обёртка остаётся
в коде до очистки (этап 7); здесь остаётся структурный инвариант на обёртки."""

import ast
from pathlib import Path


def test_wrappers_import_no_store_adapter():
    banned = ("gspread", "google", "bitrix", "sheets", "crm", "requests", "httpx")
    for path in Path("src/mcp/wrappers").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not any(b in name.lower().split(".") or b in name.lower() for b in banned), (path, name)
