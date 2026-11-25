"""Инструменты сессии оконного бота: propose/update черновика, вопрос, форма, чтение своих заказов.

Проверяются конкретные значения нормализации (Python, не модель), сохранение неупомянутых данных,
отклонение неявных и устаревших ссылок и согласованность ``finish_turn`` с состоянием сессии.
"""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime

import pytest

from src.config import Config
from src.interfaces.fakes import FakeOrderRepository
from src.mcp.cli import dispatch
from src.models import Order, OrderItem


def call(tool, **args):
    return dispatch(tool, args)


def item(width="1000", height="1200", qty="2", ptype="Окно", **kw):
    return {"product_type": ptype, "width": width, "height": height, "quantity": qty, "source_text": "x", **kw}


def make_order(order_id="20261124-AAA111", uid=42, status="Новый"):
    return Order(
        order_id=order_id,
        created_at=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
        telegram_user_id=uid,
        customer_name="Павел",
        phone="+375 (29) 000-00-21",
        items=[OrderItem(item_id="i1", product_type="Окно", width_mm=1000, height_mm=1200, quantity=2)],
        status=status,
    )


@pytest.fixture
def orders_repo(monkeypatch):
    repo = FakeOrderRepository([make_order(), make_order(order_id="20261124-BBB222", uid=77, status="В работе")])
    monkeypatch.setattr("src.mcp.wrappers.order_tools._order_repository", lambda: repo)
    return repo


def test_get_session_without_draft(chat):
    env = call("get_session")
    assert env["ok"] and env["today"] == "2026-09-02" and env["timezone"] == Config.CA_TZ
    assert env["draft"] is None and env["missing_fields"] is None and env["ready"] is False


def test_propose_draft_normalizes_example_1(chat):
    env = call(
        "propose_draft",
        items=[item()],
        contact={"name": "павел", "phone": "+375 29 000-00-21"},
    )
    d = env["draft"]
    assert d["version"] == 1
    assert d["items"][0]["item_id"] == "i1"
    assert (d["items"][0]["width_mm"], d["items"][0]["height_mm"], d["items"][0]["quantity"]) == (1000, 1200, 2)
    assert d["contact"] == {"name": "Павел", "phone": "+375 (29) 000-00-21", "email": None}
    assert env["missing_fields"] == [] and env["ready"] is True


def test_propose_draft_normalizes_example_2_cm_and_word_quantity(chat):
    env = call(
        "propose_draft",
        items=[item(width="70 см", height="210 см", qty="одна", ptype="Дверь балконная")],
        contact={"name": "анна", "phone": "80290000022"},
    )
    first = env["draft"]["items"][0]
    assert (first["width_mm"], first["height_mm"], first["quantity"]) == (700, 2100, 1)
    assert env["draft"]["contact"]["phone"] == "+375 (29) 000-00-22"


def test_propose_draft_missing_values_stay_none_and_are_computed_by_python(chat):
    env = call("propose_draft", items=[{"product_type": "Окно", "quantity": "2"}])
    first = env["draft"]["items"][0]
    assert first["width_mm"] is None and first["height_mm"] is None
    assert env["missing_fields"] == ["изделие 1: ширина", "изделие 1: высота", "имя", "телефон"]
    assert env["ready"] is False


def test_propose_draft_rejects_missing_fields_from_the_model(chat):
    env = call("propose_draft", items=[item()], missing_fields=[])
    assert env["ok"] is False and env["error"]["type"] == "validation"
    assert chat.load_session().order_draft is None


@pytest.mark.parametrize(
    "bad",
    [
        {"items": []},
        {"items": "окно"},
        {"items": [item(width={"мм": 1000})]},
        {"items": [item(width="0")]},
        {"items": [item(width="-5")]},
        {"items": [item(qty="0")]},
        {"items": [item(qty="полтора")]},
        {"items": [item(qty=2.5)]},
        {"items": [item()], "contact": {"name": "Павел", "username": "pavel"}},
    ],
)
def test_propose_draft_rejects_bad_values(chat, bad):
    assert call("propose_draft", **bad)["ok"] is False
    assert chat.load_session().order_draft is None


def test_propose_draft_replacement_keeps_id_and_bumps_version(chat):
    first = call("propose_draft", items=[item()], contact={"name": "Павел", "phone": "80290000021"})["draft"]
    second = call("propose_draft", items=[item(qty="3")])["draft"]
    assert second["draft_id"] == first["draft_id"] and second["version"] == 2
    assert second["items"][0]["quantity"] == 3 and second["contact"]["name"] is None


def _propose_two(chat):
    return call(
        "propose_draft",
        items=[item(), item(width="500", height="500", qty="1")],
        contact={"name": "Павел", "phone": "80290000021", "email": "p@example.com"},
    )["draft"]


def test_update_set_item_fields_keeps_other_items_and_contacts(chat):
    _propose_two(chat)
    ops = [{"op": "set_item_fields", "ref": {"number": 1}, "width": "1100"}]
    env = call("update_draft", expected_version=1, ops=ops)
    d = env["draft"]
    assert d["version"] == 2
    assert (d["items"][0]["width_mm"], d["items"][0]["height_mm"], d["items"][0]["quantity"]) == (1100, 1200, 2)
    assert (d["items"][1]["width_mm"], d["items"][1]["height_mm"]) == (500, 500)
    assert d["contact"]["name"] == "Павел" and d["contact"]["email"] == "p@example.com"


def test_update_by_item_id_and_unmentioned_fields_survive(chat):
    _propose_two(chat)
    ops = [{"op": "set_item_fields", "ref": {"item_id": "i2"}, "quantity": "5"}]
    env = call("update_draft", expected_version=1, ops=ops)
    d = env["draft"]
    assert d["items"][1]["quantity"] == 5 and d["items"][1]["width_mm"] == 500
    assert d["items"][0]["quantity"] == 2


def test_update_add_and_remove_are_explicit(chat):
    _propose_two(chat)
    added = call("update_draft", expected_version=1, ops=[{"op": "add_item", "item": item(qty="1", ptype="Дверь")}])
    assert [i["item_id"] for i in added["draft"]["items"]] == ["i1", "i2", "i3"]
    removed = call("update_draft", expected_version=2, ops=[{"op": "remove_item", "ref": {"number": 2}}])
    assert [i["item_id"] for i in removed["draft"]["items"]] == ["i1", "i3"]


def test_update_contact_preserves_unmentioned_and_clears_only_explicitly(chat):
    _propose_two(chat)
    env = call("update_draft", expected_version=1, ops=[{"op": "set_contact", "phone": "+375 29 111-22-33"}])
    contact = env["draft"]["contact"]
    assert contact == {"name": "Павел", "phone": "+375 (29) 111-22-33", "email": "p@example.com"}
    cleared = call("update_draft", expected_version=2, ops=[{"op": "clear_contact_fields", "fields": ["email"]}])
    assert cleared["draft"]["contact"]["email"] is None
    assert cleared["draft"]["contact"]["name"] == "Павел"


def test_update_without_draft_is_refused(chat):
    env = call("update_draft", expected_version=1, ops=[{"op": "remove_item", "ref": {"number": 1}}])
    assert env["error"]["type"] == "no_draft"


def test_update_stale_version_is_refused_and_changes_nothing(chat):
    _propose_two(chat)
    call("update_draft", expected_version=1, ops=[{"op": "set_item_fields", "ref": {"number": 1}, "width": "1100"}])
    env = call("update_draft", expected_version=1, ops=[{"op": "remove_item", "ref": {"number": 1}}])
    assert env["error"]["type"] == "stale_version"
    draft = chat.load_session().order_draft
    assert len(draft.items) == 2 and draft.version == 2


@pytest.mark.parametrize(
    "ref",
    [{"item_id": "i99"}, {"number": 5}, {"item_id": "i1", "number": 2}],
)
def test_update_bad_item_refs_are_errors_not_guesses(chat, ref):
    _propose_two(chat)
    env = call("update_draft", expected_version=1, ops=[{"op": "set_item_fields", "ref": ref, "width": "1100"}])
    assert env["ok"] is False and env["error"]["type"] in ("not_found", "ambiguous_item")
    assert len(chat.load_session().order_draft.items) == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"expected_version": 1, "ops": []},
        {"expected_version": 1, "ops": [{"op": "drop_table"}]},
        {"expected_version": 1, "ops": [{"op": "set_item_fields", "ref": {"number": 1}, "missing_fields": []}]},
        {"ops": [{"op": "remove_item", "ref": {"number": 1}}]},
    ],
)
def test_update_rejects_unknown_ops_and_fields(chat, bad):
    _propose_two(chat)
    assert call("update_draft", **bad)["error"]["type"] == "validation"


def test_ask_question_is_stored_and_finish_turn_question_is_consistent(chat):
    chat.begin_turn()
    assert call("finish_turn", outcome="question", message="?")["error"]["type"] == "no_question"
    call("ask_question", question="Какие размеры окон нужны?")
    assert chat.load_session().clarification.question == "Какие размеры окон нужны?"
    assert call("finish_turn", outcome="question", message="Какие размеры окон нужны?")["ok"]
    assert chat.load_session().turn_outcome.outcome == "question"


def test_draft_mutations_reset_the_card_view(chat):
    from src.models import UiState

    chat.update_session(lambda s: setattr(s, "ui", UiState(view="item_edit", line_id=1)))
    call("propose_draft", items=[item()])
    assert chat.load_session().ui.view == "card"
    chat.update_session(lambda s: setattr(s, "ui", UiState(view="contact_edit")))
    call("update_draft", expected_version=1, ops=[{"op": "set_contact", "name": "Иван"}])
    assert chat.load_session().ui.view == "card"
    chat.update_session(lambda s: setattr(s, "ui", UiState(view="item_edit", line_id=1)))
    call("ask_question", question="?")
    assert chat.load_session().ui.view == "card"


def test_non_request_finishes_with_answer_and_no_draft(chat):
    chat.begin_turn()
    assert call("finish_turn", outcome="answer", message="Я помогаю только с заказами окон и дверей.")["ok"]
    assert chat.load_session().order_draft is None


def test_finish_turn_draft_needs_a_draft_from_this_turn(chat):
    chat.begin_turn()
    assert call("finish_turn", outcome="draft", message="ok")["error"]["type"] == "no_draft"
    call("propose_draft", items=[item()])
    assert call("finish_turn", outcome="draft", message="ok")["ok"]
    assert chat.load_session().turn_outcome.outcome == "draft"


def test_old_draft_does_not_satisfy_a_new_turn(chat):
    chat.begin_turn()
    call("propose_draft", items=[item()])
    chat.begin_turn()
    assert call("finish_turn", outcome="draft")["error"]["type"] == "no_draft"


def test_second_finish_turn_in_one_turn_fails(chat):
    chat.begin_turn()
    assert call("finish_turn", outcome="answer", message="ответ")["ok"]
    assert call("finish_turn", outcome="answer", message="again")["error"]["type"] == "already_finished"
    chat.begin_turn()
    assert call("finish_turn", outcome="answer", message="new turn")["ok"]


def test_finish_turn_form_and_message_rules(chat):
    chat.begin_turn()
    assert call("finish_turn", outcome="form")["error"]["type"] == "no_form"
    assert call("finish_turn", outcome="answer", message="  ")["error"]["type"] == "validation"
    form = call("send_order_form")["form"]
    assert "Нужно окно 1000х1200" in form
    assert call("finish_turn", outcome="form")["ok"]
    assert chat.load_session().turn_outcome.message == form


def test_report_friction_appends_jsonl(chat):
    call("report_friction", summary="модель не поняла ссылку", details="d")
    call("report_friction", summary="second")
    rows = [json.loads(x) for x in open(Config.FRICTION_LOG, encoding="utf-8")]
    assert [r["summary"] for r in rows] == ["модель не поняла ссылку", "second"] and rows[0]["chat_id"] == 42


def test_list_my_orders_returns_only_own_orders(chat, orders_repo):
    chat.update_session(lambda s: setattr(s, "telegram_user_id", 42))
    env = call("list_my_orders")
    assert [o["order_id"] for o in env["orders"]] == ["20261124-AAA111"]
    assert env["orders"][0]["status"] == "Новый"
    assert ("create_order",) not in [c[:1] for c in orders_repo.calls]


def test_get_my_order_foreign_and_unknown_are_indistinguishable(chat, orders_repo):
    chat.update_session(lambda s: setattr(s, "telegram_user_id", 42))
    own = call("get_my_order", order_id="20261124-AAA111")
    assert own["ok"] and own["order"]["customer_name"] == "Павел"
    foreign = call("get_my_order", order_id="20261124-BBB222")
    unknown = call("get_my_order", order_id="20990101-ZZZ999")
    assert foreign["error"]["type"] == unknown["error"]["type"] == "not_found"


def test_order_reads_require_the_bot_set_owner(chat, orders_repo):
    assert call("list_my_orders")["error"]["type"] == "no_owner"
    assert call("get_my_order", order_id="20261124-AAA111")["error"]["type"] == "no_owner"
    assert orders_repo.calls == []


def test_no_mcp_tool_creates_orders_or_changes_status(chat, orders_repo):
    chat.update_session(lambda s: setattr(s, "telegram_user_id", 42))
    chat.begin_turn()
    call("propose_draft", items=[item()], contact={"name": "Павел", "phone": "80290000021"})
    call("update_draft", expected_version=1, ops=[{"op": "set_contact", "name": "Иван"}])
    call("list_my_orders")
    call("get_my_order", order_id="20261124-AAA111")
    call("finish_turn", outcome="draft", message="ok")
    methods = {c[0] for c in orders_repo.calls}
    assert methods <= {"list_orders", "get_order"}
    assert call("create_order", order_id="x")["error"]["type"] == "unknown_tool"
    assert call("set_status", order_id="x", status="Готов")["error"]["type"] == "unknown_tool"


def test_real_cli_run_reads_back_the_session(chat):
    """Настоящий путь: ``python -m src.mcp.cli`` в новом процессе, затем чтение session.json."""
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
    env.update(
        {
            "CA_CHAT_DIR": Config.CA_CHAT_DIR,
            "CA_TZ": "Europe/Moscow",
            "CA_SKIP_DOTENV": "1",
            "PYTHONUTF8": "1",
        }
    )
    out = subprocess.run(
        [sys.executable, "-m", "src.mcp.cli", "propose_draft", "--json", json.dumps({"items": [item()]})],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**env, "RUN_TELEMETRY_LOG": os.devnull},
        check=False,
    )  # fmt: skip
    assert out.returncode == 0, out.stdout + out.stderr
    assert json.loads(out.stdout)["ok"] is True, out.stdout + out.stderr
    stored = json.loads((chat.dir / "session.json").read_text(encoding="utf-8"))
    assert stored["order_draft"]["items"][0]["width_mm"] == 1000
