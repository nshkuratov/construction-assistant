"""ЕДИНСТВЕННЫЙ, кто создаёт заказы во вкладке «Заказы» (источник истины; CRM-этапа больше нет).

Заказ создаётся только после явного подтверждения. Номер заказа и его состав фиксируются
write-ahead записью в каталоге чата ДО первого обращения к Sheets, поэтому повтор после сбоя
(в том числе «5xx после фактической записи») использует тот же номер и тот же состав, а
репозиторий по нему находит уже созданный заказ — дубль невозможен. Повторное подтверждение
того же ``(draft_id, version)`` возвращает первый результат. Аудит — только технические поля:
ни имени, ни телефона, ни почты, ни состава, ни текста пользователя.
"""

import asyncio
from pathlib import Path

from src.config import Config
from src.domain.orders import draft_ready, new_order_id, now_in_tz
from src.interfaces.errors import SheetsError
from src.interfaces.orders import OrderRepository
from src.models import Order, OrderCommitResult, OrderDraft
from src.services.locks import Locks
from src.session.store import SessionStore
from src.utils.persistence import append_jsonl, atomic_write_json, safe_load_json
from src.utils.timeutil import utcnow_iso

RECORD_NAME = "order_commit_record.json"


class OrderCommitRefused(Exception):
    """Сохранение нельзя начать: нет такого черновика, версия устарела, черновик пуст или не готов."""


class OrderCommitService:
    def __init__(
        self,
        repository: OrderRepository,
        locks: Locks | None = None,
        data_dir: str | None = None,
        audit_path: str = "logs/commits.jsonl",
        tz: str | None = None,
    ):
        self._repo = repository
        self._locks = locks or Locks()
        self._data_dir = data_dir
        self._audit_path = audit_path
        self._tz = tz or Config.CA_TZ

    async def commit(self, chat_id: int, draft_id: str, version: int) -> OrderCommitResult:
        store = SessionStore(chat_id, self._data_dir)
        draft = self._pending_or_done(store, draft_id, version)
        if isinstance(draft, OrderCommitResult):
            return draft
        async with self._locks.tab_lock(f"orders:{chat_id}"):
            draft = self._pending_or_done(store, draft_id, version)
            if isinstance(draft, OrderCommitResult):
                return draft
            self._check_draft(store, draft)
            return await self._commit_locked(store, draft)

    def _pending_or_done(self, store: SessionStore, draft_id: str, version: int) -> OrderDraft | OrderCommitResult:
        """Ожидающий черновик или первый результат, если именно этот (черновик, версия) уже сохранён."""
        session = store.load_session()
        draft = session.order_draft
        if draft is None or draft.draft_id != draft_id:
            raise OrderCommitRefused("no such draft")
        if draft.version != version:
            raise OrderCommitRefused("stale version")
        if draft.status == "committed":
            if session.last_order_commit is None or session.last_order_commit.draft_id != draft_id:
                raise OrderCommitRefused("committed draft has no result")
            return session.last_order_commit
        return draft

    @staticmethod
    def _check_draft(store: SessionStore, draft: OrderDraft) -> None:
        if not draft.items:
            raise OrderCommitRefused("empty draft")
        if not draft_ready(draft):  # готовность пересчитывается здесь, кнопке «Сохранить» не доверяем
            raise OrderCommitRefused("draft is not ready")
        if store.load_session().telegram_user_id is None:
            raise OrderCommitRefused("no telegram user id in session")

    async def _commit_locked(self, store: SessionStore, draft: OrderDraft) -> OrderCommitResult:
        try:
            order = self._write_ahead_order(store, draft)
        except OrderCommitRefused:
            raise
        try:
            await asyncio.to_thread(self._repo.create_order, order)
        except SheetsError as exc:
            result = OrderCommitResult(draft_id=draft.draft_id, ok=False, order_id=order.order_id, error=str(exc))
            self._audit(store, draft, result)
            return result  # черновик и write-ahead запись остаются: «Повторить» продолжит с того же номера
        result = OrderCommitResult(draft_id=draft.draft_id, ok=True, order_id=order.order_id)
        self._mark_committed(store, draft, result)
        self._record_path(store).unlink(missing_ok=True)
        self._audit(store, draft, result)
        return result

    def _write_ahead_order(self, store: SessionStore, draft: OrderDraft) -> Order:
        """Заказ из сохранённой записи (тот же номер и состав) или новый, записанный ДО вызова Sheets."""
        record = safe_load_json(str(self._record_path(store)), default=None)
        if record and record.get("draft_id") == draft.draft_id and record.get("version") == draft.version:
            return Order.model_validate(record["order"])
        session = store.load_session()
        if session.telegram_user_id is None:
            raise OrderCommitRefused("no telegram user id in session")
        order = Order(
            order_id=new_order_id(now_in_tz(self._tz)),
            created_at=now_in_tz(self._tz),
            telegram_user_id=session.telegram_user_id,
            customer_name=draft.contact.name,
            phone=draft.contact.phone,
            email=draft.contact.email,
            items=draft.items,
        )
        atomic_write_json(
            str(self._record_path(store)),
            {"draft_id": draft.draft_id, "version": draft.version, "order": order.model_dump(mode="json")},
        )
        return order

    def _mark_committed(self, store: SessionStore, draft: OrderDraft, result: OrderCommitResult) -> None:
        def _mark(s) -> None:
            if s.order_draft is not None and s.order_draft.draft_id == draft.draft_id:
                if s.order_draft.version == draft.version:
                    s.order_draft.status = "committed"
            s.last_order_commit = result

        store.update_session(_mark)

    @staticmethod
    def _record_path(store: SessionStore) -> Path:
        return store.dir / RECORD_NAME

    def _audit(self, store: SessionStore, draft: OrderDraft, result: OrderCommitResult) -> None:
        append_jsonl(
            self._audit_path,
            {
                "ts": utcnow_iso(),
                "chat_id": store.chat_id,
                "draft_id": draft.draft_id,
                "version": draft.version,
                "order_id": result.order_id,
                "ok": result.ok,
                "error": result.error,
            },
        )
