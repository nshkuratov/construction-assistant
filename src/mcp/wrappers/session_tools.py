"""Инструменты сессии оконного бота: только чтение и обновление ``session.json``.

``propose_draft`` и ``update_draft`` сохраняют черновик заказа для подтверждения клиентом; ничто
здесь не создаёт заказ и не пишет в Google Sheets — заказ создаёт только сервис подтверждённой
записи после явного подтверждения. Модель передаёт сырые значения; нормализация и вычисление
недостающих полей — детерминированные функции ``src/domain/orders.py``, их результат модели
не принимается на веру.
"""

from datetime import UTC, datetime
from pathlib import Path

from src.config import Config
from src.domain.dates import today
from src.domain.orders import (
    draft_ready,
    missing_fields,
    normalize_name,
    normalize_phone,
    normalize_quantity,
    parse_dimension_mm,
)
from src.mcp.errors import VALIDATION, ToolError
from src.mcp.registry import register_tool
from src.models import (
    ChatSession,
    Clarification,
    CustomerContact,
    EngineOutcome,
    OrderDraft,
    OrderItem,
    UiState,
)
from src.session.store import SessionStore, new_draft_id
from src.utils.persistence import append_jsonl, atomic_write_json, safe_load_json

_FORM_TEMPLATE = Path(__file__).resolve().parent.parent / "order_form.md"


def open_store() -> SessionStore:
    if not Config.CA_CHAT_DIR:
        raise ToolError("no_chat", "CA_CHAT_DIR is not set: the tool has no chat to work on")
    return SessionStore.from_chat_dir(Config.CA_CHAT_DIR)


def _turn_state(store: SessionStore, session: ChatSession) -> dict:
    """Что этот ход уже сделал. Хранится рядом с сессией; сбрасывается при смене ``turn_id``."""
    state = safe_load_json(str(store.dir / "turn_state.json"), default=None) or {}
    if state.get("turn_id") != session.turn_id:
        return {"turn_id": session.turn_id}
    return state


def _save_turn_state(store: SessionStore, state: dict) -> None:
    atomic_write_json(str(store.dir / "turn_state.json"), state)


def _normalized_type(raw) -> str | None:
    if raw is None:
        return None
    return " ".join(str(raw).split()) or None


def _normalized_dimension(raw, field: str) -> int | None:
    """Размер в мм из сырого значения. Непереданное — ``None``; нечитаемое — ошибка валидации,
    а не догадка."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, str) and raw.strip().startswith("-"):
        raise ToolError(VALIDATION, f"размер должен быть положительным: {raw!r}")
    try:
        value = parse_dimension_mm(raw)
    except ValueError as e:
        raise ToolError(VALIDATION, str(e)) from None
    if value is None:
        raise ToolError(VALIDATION, f"cannot read a size in mm from {raw!r} for {field}: ask the customer")
    return value


def _normalized_quantity(raw) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        return normalize_quantity(raw)
    except ValueError as e:
        raise ToolError(VALIDATION, str(e)) from None


def _normalized_email(raw) -> str | None:
    if raw is None:
        return None
    return " ".join(str(raw).split()) or None


def _build_item(raw: dict, item_id: str) -> OrderItem:
    return OrderItem(
        item_id=item_id,
        product_type=_normalized_type(raw.get("product_type")),
        width_mm=_normalized_dimension(raw.get("width"), "width"),
        height_mm=_normalized_dimension(raw.get("height"), "height"),
        quantity=_normalized_quantity(raw.get("quantity")),
        source_text=raw.get("source_text", ""),
    )


def _build_contact(raw: dict | None, base: CustomerContact | None = None) -> CustomerContact:
    """Контакты из сырых значений поверх ``base``: неупомянутые (``None`` или пустые) поля
    сохраняются прежними, очищаются только явной операцией ``clear_contact_fields``."""
    contact = base.model_copy(deep=True) if base else CustomerContact()
    raw = raw or {}
    if raw.get("name") is not None and str(raw["name"]).strip():
        contact.name = normalize_name(raw["name"])
    if raw.get("phone") is not None and str(raw["phone"]).strip():
        contact.phone = normalize_phone(raw["phone"])
    if raw.get("email") is not None and str(raw["email"]).strip():
        contact.email = _normalized_email(raw["email"])
    return contact


def _resolve_ref(items: list[OrderItem], ref: dict) -> int:
    """Индекс изделия по ``item_id`` или номеру (с 1). Несуществующая ссылка и противоречивые
    ``item_id`` + ``number`` — ошибки-результаты, приводящие к уточняющему вопросу, а не к догадке."""
    item_id, number = ref.get("item_id"), ref.get("number")
    if item_id is None and number is None:
        raise ToolError(VALIDATION, "an item reference needs item_id or number")
    by_id = next((i for i, it in enumerate(items) if it.item_id == item_id), None) if item_id is not None else None
    if item_id is not None and by_id is None:
        raise ToolError("not_found", f"no item {item_id!r} in the draft")
    by_number = number - 1 if number is not None else None
    if by_number is not None and not 0 <= by_number < len(items):
        raise ToolError("not_found", f"no item number {number} in the draft")
    if by_id is not None and by_number is not None and by_id != by_number:
        raise ToolError(
            "ambiguous_item",
            f"item_id {item_id!r} and number {number} point to different items: ask the customer which one",
        )
    return by_id if by_id is not None else by_number  # type: ignore[return-value]


def _next_item_id(items: list[OrderItem]) -> str:
    numbers = [int(it.item_id[1:]) for it in items if it.item_id.startswith("i") and it.item_id[1:].isdigit()]
    return f"i{max(numbers, default=0) + 1}"


def _draft_result(draft: OrderDraft) -> dict:
    return {"draft": draft, "missing_fields": missing_fields(draft), "ready": draft_ready(draft)}


def _mark_draft_stored(store: SessionStore, session: ChatSession) -> None:
    state = _turn_state(store, session)
    state["draft_stored"] = True
    _save_turn_state(store, state)


def get_session(_params: dict) -> dict:
    store = open_store()
    session = store.load_session()
    draft = session.order_draft
    return {
        "chat_id": session.chat_id,
        "today": today().isoformat(),
        "timezone": Config.CA_TZ,
        "draft": draft,
        "missing_fields": missing_fields(draft) if draft else None,
        "ready": draft_ready(draft) if draft else False,
        "history": session.history,
        "turn_id": session.turn_id,
    }


def propose_draft(params: dict) -> dict:
    """Создаёт черновик из первой заявки или полностью заменяет текущий. Замена сохраняет
    ``draft_id`` и поднимает ``version``, чтобы устаревшие кнопки не применились к новому черновику."""
    store = open_store()
    session = store.load_session()
    old = session.order_draft
    items = [_build_item(raw, f"i{index}") for index, raw in enumerate(params["items"], start=1)]
    draft = OrderDraft(
        draft_id=old.draft_id if old else new_draft_id(),
        version=(old.version + 1) if old else 1,
        items=items,
        contact=_build_contact(params.get("contact")),
    )

    def _store(s: ChatSession) -> None:
        s.order_draft = draft
        s.clarification = None
        s.ui = UiState()  # после изменения черновика карточка показывает основной вид

    saved = store.update_session(_store)
    _mark_draft_stored(store, saved)
    return _draft_result(draft)


def update_draft(params: dict) -> dict:
    """Применяет явные операции к актуальной версии черновика. Пропуск изделия в операциях его
    не удаляет; неупомянутые контакты сохраняются; устаревшая версия отклоняется."""
    store = open_store()
    session = store.load_session()
    draft = session.order_draft
    if draft is None:
        raise ToolError("no_draft", "there is no order draft: use propose_draft for the first request")
    if params["expected_version"] != draft.version:
        raise ToolError(
            "stale_version",
            f"the draft is at version {draft.version}: call get_session and retry with the current version",
        )
    items = [it.model_copy(deep=True) for it in draft.items]
    contact = draft.contact.model_copy(deep=True)
    for op in params["ops"]:
        kind = op["op"]
        if kind == "set_item_fields":
            item = items[_resolve_ref(items, op["ref"])]
            if op.get("product_type") is not None and str(op["product_type"]).strip():
                item.product_type = _normalized_type(op["product_type"])
            if op.get("width") is not None:
                item.width_mm = _normalized_dimension(op["width"], "width")
            if op.get("height") is not None:
                item.height_mm = _normalized_dimension(op["height"], "height")
            if op.get("quantity") is not None:
                item.quantity = _normalized_quantity(op["quantity"])
        elif kind == "add_item":
            items.append(_build_item(op["item"], _next_item_id(items)))
        elif kind == "remove_item":
            items.pop(_resolve_ref(items, op["ref"]))
        elif kind == "set_contact":
            contact = _build_contact(op, base=contact)
        elif kind == "clear_contact_fields":
            for field in op["fields"]:
                setattr(contact, field, None)
    updated = OrderDraft(draft_id=draft.draft_id, version=draft.version + 1, items=items, contact=contact)

    def _store(s: ChatSession) -> None:
        s.order_draft = updated
        s.clarification = None
        s.ui = UiState()  # после изменения черновика карточка показывает основной вид

    saved = store.update_session(_store)
    _mark_draft_stored(store, saved)
    return _draft_result(updated)


def ask_question(params: dict) -> dict:
    store = open_store()
    clarification = Clarification(
        question=params["question"], options=[], source_text=params.get("source_text", "")
    )

    def _store(s: ChatSession) -> None:
        s.clarification = clarification
        s.ui = UiState()  # вопрос показывается вместе с основным видом карточки

    saved = store.update_session(_store)
    state = _turn_state(store, saved)
    state["question"] = True
    _save_turn_state(store, state)
    return {"clarification": clarification}


def send_order_form(_params: dict) -> dict:
    store = open_store()
    text = _FORM_TEMPLATE.read_text(encoding="utf-8").strip()
    state = _turn_state(store, store.load_session())
    state["form_text"] = text
    _save_turn_state(store, state)
    return {"form": text}


def report_friction(params: dict) -> dict:
    store = open_store()
    session = store.load_session()
    append_jsonl(
        Config.FRICTION_LOG,
        {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "chat_id": session.chat_id,
            "turn_id": session.turn_id,
            "summary": params["summary"],
            "details": params.get("details"),
        },
    )
    return {"logged": True}


def finish_turn(params: dict) -> dict:
    store = open_store()
    outcome, message = params["outcome"], params["message"]
    session = store.load_session()
    state = _turn_state(store, session)

    if session.turn_outcome is not None:
        raise ToolError("already_finished", "finish_turn was already called in this turn")
    if outcome == "draft" and not state.get("draft_stored"):
        raise ToolError("no_draft", "outcome 'draft' needs propose_draft or update_draft in this turn")
    if outcome == "question" and not state.get("question"):
        raise ToolError("no_question", "outcome 'question' needs ask_question in this turn")
    if outcome == "form":
        if not state.get("form_text"):
            raise ToolError("no_form", "outcome 'form' needs send_order_form in this turn")
        message = message or state["form_text"]
    if outcome in ("answer", "error") and not message.strip():
        raise ToolError(VALIDATION, f"outcome {outcome!r} needs a message")

    def _finish(s: ChatSession) -> None:
        s.turn_outcome = EngineOutcome(outcome=outcome, message=message)

    store.update_session(_finish)
    return {"finished": True, "outcome": outcome}


for _name, _handler in {
    "get_session": get_session,
    "propose_draft": propose_draft,
    "update_draft": update_draft,
    "ask_question": ask_question,
    "send_order_form": send_order_form,
    "report_friction": report_friction,
    "finish_turn": finish_turn,
}.items():
    register_tool(_name, _handler)
