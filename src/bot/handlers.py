"""Обработчики Telegram оконного бота: тонкий слой над карточкой черновика, движком и сервисами.

Конкурентность: один ``asyncio.Lock`` на чат защищает каждое изменение сессии (тексты, кнопки,
команды). Ход движка держит его весь ход; текст, пришедший за это время, ждёт в FIFO-очереди замка,
поэтому один чат выполняет один ход за раз, а другие чаты не блокируются. Движок пишет сессию через
MCP-инструменты, поэтому бот после хода перечитывает её с диска и никогда не записывает обратно
копию, прочитанную до хода.

Доверенный контекст: ``telegram_user_id`` берётся из ``Update.effective_user.id`` при каждом
сообщении и callback. Имя профиля, фамилия и username Telegram не запрашиваются и не сохраняются.
Заказ создаёт только ``OrderCommitService`` после явного подтверждения кнопкой; MCP-инструменты
и рендер карточки ничего не записывают.
"""

import asyncio
import logging
import re

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from src.bot.auth import is_allowed
from src.bot.card import (
    Button,
    CallbackError,
    CancelIntent,
    CommitIntent,
    RetryIntent,
    apply,
    apply_text,
    decode,
    encode_card,
    encode_order,
    encode_reorder,
    encode_retry,
    render,
)
from src.bot.telegram_view import CardMessenger
from src.config import Config
from src.domain.orders import format_item
from src.interfaces.engine import Engine
from src.interfaces.errors import SheetsError
from src.interfaces.orders import OrderRepository
from src.models import ORDER_STATUSES, ChatSession, CustomerContact, EngineOutcome, Order, OrderDraft, UiState
from src.services.locks import Locks
from src.services.order_commit import OrderCommitRefused, OrderCommitService
from src.session.store import SessionStore, new_draft_id
from src.utils.persistence import load_jsonl_tail

logger = logging.getLogger(__name__)

REFUSAL = "Доступ закрыт. Попросите администратора добавить ваш чат (чат ID: {chat_id})."
BUSY_TEXT = "⏳ Ещё разбираю предыдущее сообщение — обработаю следом"
WORKING_TEXT = "⏳ Разбираю заявку…"
CALLBACK_BUSY = "⏳ Подождите…"
VOICE_HINT = (
    "Голосовые сообщения я не слушаю. Нажмите на значок микрофона на клавиатуре Telegram, "
    "продиктуйте заявку и отправьте получившийся текст."
)
HELP_TEXT = (
    "Я помогаю оформить заказ на окна и двери.\n\n"
    "Напишите заявку одним сообщением, например:\n"
    "«Нужно окно 1000х1200, 2 шт. Иван, +375 29 000-00-21»\n"
    "Можно продиктовать текст микрофоном на клавиатуре Telegram.\n\n"
    "Я покажу черновик: в нём можно изменить или удалить изделие, добавить новое и поменять "
    "контакты. Пока вы не нажмёте «✅ Сохранить заказ», ничего не сохраняется.\n\n"
    "Команды:\n"
    "/new — начать новый заказ\n"
    "/orders — мои заказы и их статусы\n"
    "/help — эта справка\n\n"
    "Дополнительные изделия к сохранённому заказу оформляются дозаказом — новым заказом с новым "
    "номером, прежний заказ не меняется. Заказ, который уже в работе, меняется только через менеджера."
)
NEW_DRAFT_TEXT = (
    "Опишите заказ одним сообщением: какие изделия нужны, размеры и количество, имя и телефон.\n"
    "Например: «Нужно окно 1000х1200, 2 шт. Иван, +375 29 000-00-21»"
)
NEW_DRAFT_BUSY_TEXT = (
    "У вас уже есть черновик заказа — он не потерян. Продолжите его обычным сообщением "
    "или отмените кнопкой «✖️ Отмена» под карточкой."
)
MAX_PLAIN_CHARS = 4000
MAX_ORDERS_SHOWN = 10
_FRICTION_TAIL = 50

ORDER_NOT_FOUND_TEXT = "Заказ с таким номером не найден. Ваши заказы — по команде /orders."
ORDERS_ERROR_TEXT = "Не удалось загрузить заказы. Попробуйте позже."
_ORDER_ID_RE = re.compile(r"\d{8}-[0-9A-Za-z]{4,}")
# Слова просьбы изменить/дополнить заказ; номер заказа + такое слово — детерминированный путь бота.
_REORDER_WORDS = ("добав", "дозаказ", "измен", "дополн", "убер", "удал")


def _reorder_target(text: str) -> str | None:
    """Номер заказа из просьбы изменить/дополнить его; ``None`` для обычных сообщений."""
    if not any(word in text.lower() for word in _REORDER_WORDS):
        return None
    match = _ORDER_ID_RE.search(text)
    return match[0] if match else None


def _brief_items(items) -> str:
    parts = [f"{item.product_type or 'изделие'} ×{item.quantity or '?'}" for item in items[:3]]
    if len(items) > 3:
        parts.append(f"и ещё {len(items) - 3}")
    return ", ".join(parts)


def _orders_view(orders: list[Order]) -> tuple[str, list[list[Button]]]:
    if not orders:
        return "У вас пока нет заказов.", []
    lines = ["Ваши заказы:"]
    rows = []
    for order in orders[:MAX_ORDERS_SHOWN]:
        lines.append(
            f"№ {order.order_id} · {order.created_at:%d.%m.%Y} · {order.status} — {_brief_items(order.items)}"
        )
        rows.append([Button(f"№ {order.order_id} · {order.status}", encode_order(order.order_id))])
    if len(orders) > MAX_ORDERS_SHOWN:
        lines.append(f"… и ещё {len(orders) - MAX_ORDERS_SHOWN}")
    return "\n".join(lines), rows


def _order_detail_view(order: Order) -> tuple[str, list[list[Button]]]:
    lines = [
        f"Заказ № {order.order_id}",
        f"Дата: {order.created_at:%d.%m.%Y} · Статус: {order.status}",
        "",
        *[f"{n}. {format_item(item)}" for n, item in enumerate(order.items, start=1)],
        "",
        f"👤 {order.customer_name} · {order.phone}",
        f"✉️ {order.email or 'не указана'}",
    ]
    rows = []
    if order.status == "Новый":
        rows.append([Button("🛒 Дозаказать", encode_reorder(order.order_id))])
    rows.append([Button("⬅️ К списку", encode_retry("orders"))])
    return "\n".join(lines), rows


def _order_refusal_text(order: Order) -> str:
    """Отказ изменения сохранённого заказа. Пустой MANAGER_CONTACT — нейтральный текст без выдуманных контактов."""
    contact = Config.MANAGER_CONTACT.strip()
    manager = f": {contact}" if contact else ""
    if order.status == "В работе":
        return f"Заказ № {order.order_id} уже в работе. Изменить его может только менеджер{manager}."
    if order.status == "Готов":
        return f"Заказ № {order.order_id} уже готов. Вопросы по нему — к менеджеру{manager}."
    if order.status == "Отменён":
        return f"Заказ № {order.order_id} отменён. Новый заказ можно оформить обычным сообщением."
    return f"Статус заказа № {order.order_id} сейчас уточняется. Изменить его может только менеджер{manager}."


class BotHandlers:
    def __init__(
        self,
        *,
        engine: Engine,
        orders: OrderRepository,
        commit: OrderCommitService,
        locks: Locks,
        allowed_chat_ids: frozenset[int],
        support_chat_id: int | None = None,
        data_dir: str | None = None,
    ):
        self.engine = engine
        self.orders = orders
        self.commit = commit
        self.locks = locks
        self.allowed = allowed_chat_ids
        self.support_chat_id = support_chat_id
        self.data_dir = data_dir
        self._engine_busy: set[int] = set()

    # ------------------------------------------------------------------ helpers

    def _store(self, chat_id: int) -> SessionStore:
        return SessionStore(chat_id, self.data_dir)

    async def _guard(self, update: Update) -> int | None:
        """id разрешённого чата либо ``None`` после короткого отказа."""
        chat = update.effective_chat
        if chat is None:
            return None
        if not is_allowed(chat.id, self.allowed):
            refusal = REFUSAL.format(chat_id=chat.id)
            if update.callback_query is not None:
                await update.callback_query.answer(refusal, show_alert=True)
            elif update.effective_message is not None:
                await update.effective_message.reply_text(refusal)
            return None
        return chat.id

    @staticmethod
    def _set_owner(store: SessionStore, user) -> None:
        """Запоминает доверенный Telegram ID владельца. Профиль (имя, username) не сохраняется."""
        if user is None:
            return
        if store.load_session().telegram_user_id != user.id:
            store.update_session(lambda s: setattr(s, "telegram_user_id", user.id))

    async def _support(self, bot, text: str) -> None:
        if self.support_chat_id is None:
            return
        try:
            await bot.send_message(self.support_chat_id, text)
        except TelegramError as exc:
            logger.warning("support notice not delivered: %s", type(exc).__name__)

    async def _send_card(self, bot, chat_id: int, store: SessionStore) -> None:
        """Отправляет НОВОЕ сообщение карточки (старая клавиатура убирается) и запоминает его id."""
        session = store.load_session()
        new_id = await CardMessenger(bot).send_new(chat_id, render(session), session.card_message_id)
        store.update_session(lambda s: setattr(s, "card_message_id", new_id))

    async def _edit_card(self, bot, chat_id: int, store: SessionStore, message_id: int | None = None) -> None:
        session = store.load_session()
        new_id = await CardMessenger(bot).edit(chat_id, message_id or session.card_message_id, render(session))
        if new_id != session.card_message_id:
            store.update_session(lambda s: setattr(s, "card_message_id", new_id))

    @staticmethod
    def _clear_draft(s: ChatSession) -> None:
        s.order_draft = None
        s.clarification = None
        s.ui = UiState()

    # ------------------------------------------------------------------ commands

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._guard(update) is None:
            return
        await update.effective_message.reply_text(HELP_TEXT)

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._guard(update) is None:
            return
        await update.effective_message.reply_text(HELP_TEXT)

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = await self._guard(update)
        if chat_id is None:
            return
        async with self.locks.chat_lock(chat_id):
            store = self._store(chat_id)
            self._set_owner(store, update.effective_user)
            draft = store.load_session().order_draft
            if draft is not None and draft.status == "committed":
                store.update_session(lambda s: setattr(s, "order_draft", None))
                draft = None
            if draft is not None and draft.items:
                # Существующий черновик не теряем молча: продолжить или явно отменить.
                await update.effective_message.reply_text(NEW_DRAFT_BUSY_TEXT)
                await self._send_card(context.bot, chat_id, store)
                return
            await update.effective_message.reply_text(NEW_DRAFT_TEXT)

    async def cmd_orders(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = await self._guard(update)
        if chat_id is None:
            return
        store = self._store(chat_id)
        self._set_owner(store, update.effective_user)
        await self._send_orders(context.bot, chat_id, store)

    async def _send_orders(self, bot, chat_id: int, store: SessionStore) -> None:
        uid = store.load_session().telegram_user_id
        if uid is None:
            await CardMessenger(bot).plain(chat_id, "Не удалось определить пользователя. Напишите сообщение ещё раз.")
            return
        try:
            orders = await asyncio.to_thread(self.orders.list_orders, uid)
        except SheetsError as exc:
            logger.warning("orders list failed: %s", exc)
            await CardMessenger(bot).plain(chat_id, ORDERS_ERROR_TEXT)
            return
        text, rows = _orders_view(orders)
        await CardMessenger(bot).plain(chat_id, text, rows)

    async def _read_order(self, bot, chat_id: int, store: SessionStore, order_id: str) -> Order | None:
        """Свежая запись из репозитория (не из сессии). ``None`` — после сообщения об ошибке
        или «не найден»; чужой и несуществующий номер неотличимы."""
        uid = store.load_session().telegram_user_id
        if uid is None:
            await CardMessenger(bot).plain(chat_id, "Не удалось определить пользователя. Напишите сообщение ещё раз.")
            return None
        try:
            order = await asyncio.to_thread(self.orders.get_order, order_id, uid)
        except SheetsError as exc:
            logger.warning("order read failed: %s", exc)
            await CardMessenger(bot).plain(chat_id, ORDERS_ERROR_TEXT)
            return None
        if order is None:
            await CardMessenger(bot).plain(chat_id, ORDER_NOT_FOUND_TEXT)
        return order

    async def _show_order_detail(self, bot, chat_id: int, store: SessionStore, order_id: str) -> None:
        order = await self._read_order(bot, chat_id, store, order_id)
        if order is None:
            return
        text, rows = _order_detail_view(order)
        await CardMessenger(bot).plain(chat_id, text, rows)

    async def _start_reorder(
        self, bot, chat_id: int, store: SessionStore, order_id: str, extra_text: str = ""
    ) -> None:
        """Дозаказ: только для статуса «Новый» и только НОВЫМ черновиком. Старая строка в таблице
        не меняется никогда; изделия молча не копируются; контакты подставляются для подтверждения."""
        order = await self._read_order(bot, chat_id, store, order_id)
        if order is None:
            return
        if order.status != "Новый":
            if order.status not in ORDER_STATUSES:
                logger.warning("order %s has unsupported status %r", order.order_id, order.status)
            await CardMessenger(bot).plain(chat_id, _order_refusal_text(order))
            return
        draft = store.load_session().order_draft
        if draft is not None and draft.items and draft.status == "pending":
            await CardMessenger(bot).plain(chat_id, "У вас уже есть черновик — сначала завершите или отмените его.")
            await self._send_card(bot, chat_id, store)
            return
        fresh = OrderDraft(
            draft_id=new_draft_id(),
            items=[],
            contact=CustomerContact(name=order.customer_name, phone=order.phone, email=order.email),
        )

        def _set(s: ChatSession) -> None:
            s.order_draft = fresh
            s.clarification = None
            s.ui = UiState()

        store.update_session(_set)
        await CardMessenger(bot).plain(
            chat_id,
            f"Черновик нового заказа создан (дозаказ к № {order.order_id}). Прежний заказ не изменится: "
            "дозаказ сохранится отдельным заказом с новым номером. "
            "Контакты подставлены из прежнего заказа — проверьте их.",
        )
        if extra_text:
            await self._engine_turn(bot, chat_id, extra_text)
        else:
            await self._send_card(bot, chat_id, store)
            await CardMessenger(bot).plain(chat_id, "Напишите, какие изделия нужны, например: «окно 1000х1200 — 2 шт».")

    async def on_media(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._guard(update) is None:
            return
        await update.effective_message.reply_text(VOICE_HINT)

    # ------------------------------------------------------------------ text

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Проверяется до первого await, поэтому сообщение, пришедшее посреди хода, всегда видно.
        chat = update.effective_chat
        queued = chat is not None and chat.id in self._engine_busy
        chat_id = await self._guard(update)
        if chat_id is None:
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return
        if queued:
            await update.effective_message.reply_text(BUSY_TEXT)
        async with self.locks.chat_lock(chat_id):
            bot, store = context.bot, self._store(chat_id)
            self._set_owner(store, update.effective_user)
            session = store.load_session()
            if session.ui.awaiting_input is None:
                order_id = _reorder_target(text)
                if order_id is not None:
                    await self._start_reorder(bot, chat_id, store, order_id, extra_text=text)
                    return
                await self._engine_turn(bot, chat_id, text)
                return
            result = apply_text(session, text)
            store.save_session(result.session)
            if result.unparsed_text is not None:
                await self._engine_turn(bot, chat_id, result.unparsed_text)
                return
            if result.notice:
                await CardMessenger(bot).plain(chat_id, result.notice)
            await self._edit_card(bot, chat_id, store)

    # ------------------------------------------------------------------ engine turn

    async def _engine_turn(self, bot, chat_id: int, text: str, record: bool = True) -> None:
        """Выполняет один ход движка. Вызывающий держит замок чата."""
        self._engine_busy.add(chat_id)
        messenger = CardMessenger(bot)
        try:
            status_id = await messenger.plain(chat_id, WORKING_TEXT)
            store = self._store(chat_id)
            if record:
                store.update_session(lambda s: s.history.append({"role": "user", "text": text}))
            outcome = await self.engine.handle(chat_id, text)
            session = store.update_session(
                lambda s: s.history.append(
                    {"role": "assistant", "outcome": outcome.outcome, "text": outcome.message[:300]}
                )
            )
            try:
                await bot.delete_message(chat_id, status_id)
            except TelegramError as exc:
                logger.info("status message not deleted: %s", type(exc).__name__)
            await self._deliver(bot, chat_id, store, session, outcome)
            await self._report_friction(bot, chat_id, session)
        finally:
            self._engine_busy.discard(chat_id)

    async def _deliver(
        self, bot, chat_id: int, store: SessionStore, session: ChatSession, outcome: EngineOutcome
    ) -> None:
        messenger = CardMessenger(bot)
        if outcome.outcome in ("draft", "question"):
            if outcome.outcome == "question" and outcome.message:
                await messenger.plain(chat_id, outcome.message[:MAX_PLAIN_CHARS])
            await self._send_card(bot, chat_id, store)
        elif outcome.outcome == "error":
            await messenger.plain(chat_id, outcome.message, [[Button("🔁 Повторить", encode_retry("engine"))]])
        else:
            await messenger.plain(chat_id, outcome.message[:MAX_PLAIN_CHARS] or "Готово.")

    async def _report_friction(self, bot, chat_id: int, session: ChatSession) -> None:
        if self.support_chat_id is None or session.turn_id is None:
            return
        for entry in load_jsonl_tail(Config.FRICTION_LOG, _FRICTION_TAIL):
            if entry.get("chat_id") == chat_id and entry.get("turn_id") == session.turn_id:
                await self._support(bot, f"⚠️ Трудность в чате {chat_id}: {entry.get('summary', '')}")

    # ------------------------------------------------------------------ buttons

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        chat = update.effective_chat
        busy = chat is not None and chat.id in self._engine_busy and is_allowed(chat.id, self.allowed)
        if busy:
            await query.answer(CALLBACK_BUSY)
            return
        chat_id = await self._guard(update)
        if chat_id is None:
            return
        await query.answer()
        try:
            action = decode(query.data or "")
        except CallbackError:
            logger.info("ignored callback data %r", query.data)
            return
        message_id = query.message.message_id if query.message else None
        async with self.locks.chat_lock(chat_id):
            store = self._store(chat_id)
            self._set_owner(store, query.from_user)
            await self._on_action(context.bot, chat_id, store, action, message_id)

    async def _on_action(self, bot, chat_id: int, store: SessionStore, action, message_id: int | None) -> None:
        if action.name == "order":  # переходы по заказам — без модели и без изменения черновика
            await self._show_order_detail(bot, chat_id, store, action.arg)
            return
        if action.name == "reorder":
            await self._start_reorder(bot, chat_id, store, action.arg)
            return
        session = store.load_session()
        result = apply(session, action)
        if not result.stale:
            store.save_session(result.session)
        if result.notice:
            await CardMessenger(bot).plain(chat_id, result.notice)
        intent = result.intent
        if isinstance(intent, CommitIntent):
            await self._do_commit(bot, chat_id, store, intent)
        elif isinstance(intent, CancelIntent):
            store.update_session(self._clear_draft)
            await self._edit_card(bot, chat_id, store, message_id)
        elif isinstance(intent, RetryIntent):
            await self._do_retry(bot, chat_id, store, intent.kind)
        elif result.stale or message_id == session.card_message_id or message_id is None:
            await self._edit_card(bot, chat_id, store, message_id)
        else:
            await self._send_card(bot, chat_id, store)

    async def _do_retry(self, bot, chat_id: int, store: SessionStore, kind: str) -> None:
        if kind == "orders":
            await self._send_orders(bot, chat_id, store)
            return
        last = next((h["text"] for h in reversed(store.load_session().history) if h.get("role") == "user"), None)
        if last is None:
            await CardMessenger(bot).plain(chat_id, "Не нашёл сообщение для повтора. Отправьте заявку заново.")
            return
        await self._engine_turn(bot, chat_id, last, record=False)

    # ------------------------------------------------------------------ commit

    async def _do_commit(self, bot, chat_id: int, store: SessionStore, intent: CommitIntent) -> None:
        messenger = CardMessenger(bot)
        try:
            result = await self.commit.commit(chat_id, intent.draft_id, intent.version)
        except OrderCommitRefused as exc:
            logger.info("order commit refused: %s", exc)
            await self._edit_card(bot, chat_id, store)
            return
        session = store.load_session()
        if not result.ok:
            retry = encode_card(intent.draft_id, intent.version, "ok")
            reason = result.error or "ошибка записи"
            await messenger.plain(
                chat_id,
                f"Не сохранено: {reason}\nНичего не изменилось, черновик на месте.",
                [[Button("🔁 Повторить", retry)]],
            )
            return
        old_card = session.card_message_id
        store.update_session(
            lambda s: (
                self._clear_draft(s),
                setattr(s, "card_message_id", None),
            )
        )
        if old_card is not None:
            await messenger.strip_keyboard(chat_id, old_card)
        await messenger.plain(
            chat_id,
            f"✅ Заказ № {result.order_id} сохранён. Статус: Новый.",
            [[Button("📋 Мои заказы", encode_retry("orders"))]],
        )
