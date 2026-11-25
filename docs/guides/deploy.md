# Развёртывание

## Локальный запуск (Windows)

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
npm install -g @openai/codex
copy .env.example .env   # заполнить токен, chat id, ключи
.venv\Scripts\python -m src.bot
```

Перед запуском `check_startup` проверяет токен и наличие бинарника codex (отсутствие бинарника —
предупреждение в лог, бот стартует, но ходы будут завершаться ошибкой). Бот работает в режиме
long polling и обновляет `data/heartbeat` каждые 30 секунд.

## Docker

```bash
docker compose up --build
```

Образ: Python 3.12 + Node.js 22 + codex CLI (версия — `CODEX_VERSION` в Dockerfile). Секреты
берутся из `.env`; JSON-ключ Google монтируется read-only в `/run/secrets/` и в образ не
попадает. Volumes: `bot-data` (сессии, heartbeat), `bot-logs`. Healthcheck следит за свежестью
`data/heartbeat`.

> Ограничение: на машине разработки Docker отсутствует, поэтому сборка образа проверяется только
> в CI (job `docker` в `.github/workflows/ci.yml`, тег `construction-assistant:ci`). Локально
> контейнер не запускался.

## Проверки перед выкладкой

```bash
python -m ruff check src tests
python -m pytest -q
```

CI гоняет те же проверки на Ubuntu и Windows (Python 3.12 и 3.13) плюс сборку образа.

## Эксплуатация

- Логи: `logs/engine.jsonl` (ходы движка), `logs/run_telemetry.jsonl` (вызовы MCP),
  `logs/commits.jsonl` (аудит записи), `logs/friction.jsonl` (затруднения). Все — без
  персональных данных.
- Сессии чатов: `data/chats/<chat_id>/` (session.json, write-ahead записи). Удаление каталога
  чата сбрасывает его черновик и историю; сохранённые заказы остаются в таблице.
- Обновление: `git pull`, перезапуск. Миграций нет; старые session.json читаются новой версией.
