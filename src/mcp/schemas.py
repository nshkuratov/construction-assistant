"""Типизированные модели аргументов активного набора инструментов оконного бота: по одной на
инструмент. Сервер отдаёт их как входную схему MCP, а диспетчер проверяет по ним каждый вызов.

Модель передаёт сырые значения из текста клиента; нормализация (миллиметры, телефон,
количество) и вычисление недостающих полей выполняются в Python — схемы поэтому не принимают
ни нормализованных значений, ни ``missing_fields`` от модели.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


# Сырое значение размера или количества: строка из текста клиента или число.
RawValue = str | int | float


class ItemArgs(_Args):
    """Одно изделие заявки как его поняла модель. Отсутствующее значение — ``None``;
    подставлять тип или количество по умолчанию запрещено."""

    product_type: str | None = Field(default=None, description='Product type as said: "Окно", "Дверь балконная"')
    width: RawValue | None = Field(default=None, description='Width with a unit if given: "1000", "70 см"')
    height: RawValue | None = Field(default=None, description='Height with a unit if given: "1200", "210 см"')
    quantity: RawValue | None = Field(default=None, description='Quantity: "2", "одна", "2 шт"')
    source_text: str = ""


class ContactArgs(_Args):
    """Контакты заказа. Поля, которые модель не упомянула, — ``None`` и сохраняются прежними."""

    name: str | None = None
    phone: str | None = None
    email: str | None = None


class ProposeDraftArgs(_Args):
    """Первая заявка: создание или полная замена черновика. Не принимает ``missing_fields``:
    их вычисляет Python по фактически заполненным полям."""

    items: list[ItemArgs] = Field(min_length=1, description="Every product of the request, one entry each")
    contact: ContactArgs | None = None


class ItemRef(_Args):
    """Ссылка на изделие черновика: стабильный ``item_id`` или номер в списке (с 1).
    Если даны оба и они указывают на разные изделия, это неоднозначность — ошибка."""

    item_id: str | None = None
    number: int | None = Field(default=None, ge=1)


class SetItemFieldsOp(_Args):
    """Установить поля изделия. Неупомянутые поля изделия и остальные изделия не меняются."""

    op: Literal["set_item_fields"]
    ref: ItemRef
    product_type: str | None = None
    width: RawValue | None = None
    height: RawValue | None = None
    quantity: RawValue | None = None


class AddItemOp(_Args):
    op: Literal["add_item"]
    item: ItemArgs


class RemoveItemOp(_Args):
    """Удаление изделия — только явной операцией; пропуск изделия в ответе модели его не удаляет."""

    op: Literal["remove_item"]
    ref: ItemRef


class SetContactOp(_Args):
    """Изменить контакты. Неупомянутые поля сохраняются; очистка — только ``clear_contact_fields``."""

    op: Literal["set_contact"]
    name: str | None = None
    phone: str | None = None
    email: str | None = None


class ClearContactFieldsOp(_Args):
    op: Literal["clear_contact_fields"]
    fields: list[Literal["name", "phone", "email"]] = Field(min_length=1)


UpdateDraftOp = Annotated[
    SetItemFieldsOp | AddItemOp | RemoveItemOp | SetContactOp | ClearContactFieldsOp,
    Field(discriminator="op"),
]


class UpdateDraftArgs(_Args):
    """Явные операции над существующим черновиком по актуальной версии из ``get_session``."""

    expected_version: int = Field(ge=1, description="The draft version from get_session; a stale version is refused")
    ops: list[UpdateDraftOp] = Field(min_length=1)


class AskQuestionArgs(_Args):
    question: str = Field(min_length=1)
    source_text: str = ""


class GetMyOrderArgs(_Args):
    order_id: str = Field(min_length=1)


class ReportFrictionArgs(_Args):
    summary: str
    details: str | None = None


class FinishTurnArgs(_Args):
    outcome: Literal["draft", "question", "answer", "form", "error"]
    message: str = ""


TOOL_ARGS: dict[str, type[_Args]] = {
    "ping": NoArgs,
    "get_session": NoArgs,
    "propose_draft": ProposeDraftArgs,
    "update_draft": UpdateDraftArgs,
    "ask_question": AskQuestionArgs,
    "list_my_orders": NoArgs,
    "get_my_order": GetMyOrderArgs,
    "send_order_form": NoArgs,
    "report_friction": ReportFrictionArgs,
    "finish_turn": FinishTurnArgs,
}
