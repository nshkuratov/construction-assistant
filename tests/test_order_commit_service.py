"""OrderCommitService: создание заказа только после подтверждения, без дублей и потерь черновика."""

import asyncio
import json

import pytest

from src.interfaces.fakes import FakeOrderRepository
from src.models import CustomerContact, OrderDraft, OrderItem
from src.services.order_commit import OrderCommitRefused, OrderCommitService
from src.session.store import SessionStore


def ready_draft(draft_id="d1", version=1) -> OrderDraft:
    return OrderDraft(
        draft_id=draft_id,
        version=version,
        items=[
            OrderItem(item_id="i1", product_type="Окно", width_mm=500, height_mm=500, quantity=2),
            OrderItem(item_id="i2", product_type="Дверь балконная", width_mm=700, height_mm=2100, quantity=1),
        ],
        contact=CustomerContact(name="Анна", phone="+375 (29) 000-00-22", email="anna@example.com"),
    )


@pytest.fixture
def env(tmp_path):
    repo = FakeOrderRepository()
    service = OrderCommitService(repo, data_dir=str(tmp_path), tz="Europe/Minsk")
    store = SessionStore(42, str(tmp_path))
    store.update_session(lambda s: (setattr(s, "order_draft", ready_draft()), setattr(s, "telegram_user_id", 1001)))
    return repo, service, store, tmp_path


def audit_lines(tmp_path):
    path = tmp_path / "commits.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def test_ready_draft_creates_one_order_with_expected_data(env):
    repo, service, store, _ = env
    result = await service.commit(42, "d1", 1)
    assert result.ok and result.order_id
    order = repo.get_order(result.order_id, 1001)
    assert order.customer_name == "Анна" and order.phone == "+375 (29) 000-00-22"
    assert order.email == "anna@example.com" and order.status == "Новый"
    assert [i.width_mm for i in order.items] == [500, 700]
    session = store.load_session()
    assert session.order_draft.status == "committed"
    assert session.last_order_commit == result
    assert not (store.dir / "order_commit_record.json").exists()  # write-ahead запись удалена


async def test_empty_and_incomplete_drafts_refused_without_repo_calls(env):
    repo, service, store, _ = env
    store.update_session(lambda s: setattr(s, "order_draft", OrderDraft(draft_id="d1")))
    with pytest.raises(OrderCommitRefused):
        await service.commit(42, "d1", 1)
    store.update_session(lambda s: setattr(s, "order_draft", ready_draft().model_copy(update={"items": [
        OrderItem(item_id="i1", product_type="Окно")  # без размеров и количества
    ]})))
    with pytest.raises(OrderCommitRefused):
        await service.commit(42, "d1", 1)
    assert repo.calls == []  # до репозитория дело не дошло


async def test_wrong_draft_id_and_stale_version_refused(env):
    _, service, _, _ = env
    with pytest.raises(OrderCommitRefused):
        await service.commit(42, "nope", 1)
    with pytest.raises(OrderCommitRefused):
        await service.commit(42, "d1", 99)


async def test_missing_telegram_user_id_refused(env):
    _, service, store, _ = env
    store.update_session(lambda s: setattr(s, "telegram_user_id", None))
    with pytest.raises(OrderCommitRefused):
        await service.commit(42, "d1", 1)


async def test_repeat_after_success_returns_same_order(env):
    repo, service, _, _ = env
    first = await service.commit(42, "d1", 1)
    again = await service.commit(42, "d1", 1)
    assert again == first
    assert len(repo.orders) == 1


async def test_parallel_confirms_create_one_order(env):
    repo, service, _, _ = env
    results = await asyncio.gather(*(service.commit(42, "d1", 1) for _ in range(5)))
    assert all(r.ok for r in results)
    assert len({r.order_id for r in results}) == 1
    assert len(repo.orders) == 1


async def test_failure_before_write_keeps_draft_and_retry_succeeds(env):
    repo, service, store, _ = env
    repo.fail("create_order", times=1)
    result = await service.commit(42, "d1", 1)
    assert not result.ok and result.error
    assert store.load_session().order_draft.status == "pending"  # черновик не потерян
    retry = await service.commit(42, "d1", 1)
    assert retry.ok and retry.order_id == result.order_id  # тот же номер из write-ahead записи
    assert len(repo.orders) == 1


async def test_failure_after_write_finds_order_on_retry_without_duplicate(env):
    repo, service, store, _ = env
    repo.fail("create_order", times=1, after_apply=True)  # записан, ответ потерян
    result = await service.commit(42, "d1", 1)
    assert not result.ok
    assert len(repo.orders) == 1
    retry = await service.commit(42, "d1", 1)
    assert retry.ok and retry.order_id == result.order_id
    assert len(repo.orders) == 1  # дубля нет
    assert store.load_session().order_draft.status == "committed"


async def test_two_drafts_of_one_user_create_two_orders(env):
    repo, service, store, _ = env
    first = await service.commit(42, "d1", 1)
    store.update_session(lambda s: setattr(s, "order_draft", ready_draft(draft_id="d2")))
    second = await service.commit(42, "d2", 1)
    assert first.order_id != second.order_id
    assert len(repo.orders) == 2


async def test_two_users_parallel_commits_lose_nothing(env, tmp_path):
    repo, service, _, _ = env
    other = SessionStore(43, str(tmp_path))
    other.update_session(
        lambda s: (setattr(s, "order_draft", ready_draft(draft_id="d9")), setattr(s, "telegram_user_id", 2002))
    )
    r1, r2 = await asyncio.gather(service.commit(42, "d1", 1), service.commit(43, "d9", 1))
    assert r1.ok and r2.ok and r1.order_id != r2.order_id
    assert {o.telegram_user_id for o in repo.orders} == {1001, 2002}


async def test_audit_has_technical_fields_only(env):
    repo, service, _, tmp_path = env
    repo.fail("create_order", times=1)
    await service.commit(42, "d1", 1)
    await service.commit(42, "d1", 1)
    lines = audit_lines(tmp_path)
    assert len(lines) == 2 and [ln["ok"] for ln in lines] == [False, True]
    blob = json.dumps(lines, ensure_ascii=False)
    for secret in ("Анна", "+375", "anna@example.com", "Окно", "Дверь"):
        assert secret not in blob  # ни имён, ни телефонов, ни почты, ни состава
    assert set(lines[0]) == {"ts", "chat_id", "draft_id", "version", "order_id", "ok", "error"}
