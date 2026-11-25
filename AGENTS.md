# AGENTS.md — для AI-агентов в этом репозитории

Telegram-бот оконной компании (заказы окон/дверей через Google Sheets). Активный контур:
`src/bot` + `src/engine` (codex CLI + DeepSeek) + `src/mcp` + `src/adapters/order_sheets.py` +
`src/services/order_commit.py`. Легаси строительного контура остаётся в репо с тестами, но в
сборку не входит (см. `docs/architecture.md`).

## Перед работой

- Прочитай `CHANGES_PLAN.md` (обязательные правила предметной области, журналы этапов) и
  `CHANGES_LOG.md`. При расхождении с кодом верь коду и зафиксируй расхождение.
- Проверки: `.venv/Scripts/python -m ruff check src tests` и `.venv/Scripts/python -m pytest -q`
  (make не установлен). Пропуски на Windows (POSIX fake codex, eval-харнесс) — штатные.

## Инварианты, которые нельзя нарушать

- Отсутствующие значения остаются `None`; никаких догадок (тип, количество, код страны).
- `missing_fields` и нормализацию считает только Python (`src/domain/orders.py`), не модель.
- Заказ создаёт только `OrderCommitService` после явного подтверждения; MCP и рендер не пишут.
- Одна строка на заказ во вкладке `Заказы`; чтение фильтруется по `telegram_user_id` из сессии
  (бот берёт его из `Update.effective_user.id`, не из текста).
- Неизвестный статус заказа никогда не трактуется как «Новый».
- Персональные данные и текст пользователя не попадают в технические логи, тесты и git.
- `.env`, `secrets/`, `logs/`, `data/chats/` не коммитятся; `.env` не редактируется агентом.

## Ключевые точки входа

- Плейбук агента: `src/engine/workdir/AGENTS.md` (должен совпадать с MCP-инструментами).
- MCP-контракты: `src/mcp/schemas.py`, `registry.py`, `server.py`, `wrappers/`.
- Карточка: `src/bot/card/` (чистый FSM + рендер + кодек callback).
- Тесты-ориентиры: `tests/test_session_tools.py`, `tests/test_bot_handlers.py`,
  `tests/test_bot_e2e_offline.py`, `tests/test_registry_invariants.py`.
