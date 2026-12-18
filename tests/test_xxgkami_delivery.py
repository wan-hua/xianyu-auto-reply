"""小小怪发货：替身上游配合真实 SQLite，验证耐久预占和未知结果门禁。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.client import XianyuError
from app.codec import IncomingMessage
from app.config import settings
from app.db import Database
from app.engine import DeliveryEngine
from app.runner import AccountWorker, WorkerManager
from app.upstream import Provisioned
from app.xxgkami import XXGKamiOutcomeUnknown

INSTANCE = "AbCdEf1234567890"
ORDER_ID = "synthetic-order-1"
RULE = {
    "name": "测试小小怪", "item_id": "*", "enabled": True, "mode": "xxgkami",
    "content": "你好{buyer}，卡密：{card}；{days}天；{quantity}张；实付{amount}元",
    "auto_confirm": True, "priority": 0, "remark": "",
    "software_id": INSTANCE, "duration_mode": "fixed", "fixed_days": 7,
    "days_per_cny": 1.0,
}


@pytest.fixture(autouse=True)
def delivery_settings(monkeypatch):
    monkeypatch.setattr(settings, "dry_run", False)
    monkeypatch.setattr(settings, "max_order_quantity", 50)
    monkeypatch.setattr(settings, "max_order_cny", 10000)


def incoming(*, quantity=1, amount=20.0):
    return IncomingMessage(
        chat_id="synthetic-chat", sender_id="synthetic-buyer", sender_name="测试买家",
        content="我已付款，等待你发货", item_id="synthetic-item", order_id=ORDER_ID,
        created_at=0, raw={}, order_verified=True, quantity=quantity, amount_cny_hint=amount,
    )


class FakeProvider:
    def __init__(self, *, failure=None, fail_at=1, check_claim=True):
        self.failure = failure
        self.fail_at = fail_at
        self.check_claim = check_claim
        self.calls = []
        self.revoked = []
        self.hook = None
        self.db = None
        self.account_id = None
        self.warmups = 0
        self.closed = 0

    async def provision(self, software_id, days, label, username=""):
        if self.check_claim:
            row = await self.db.fetch_one(
                "SELECT * FROM orders WHERE account_id = ? AND order_id = ?",
                (self.account_id, ORDER_ID),
            )
            assert row["status"] == "xxgkami_provisioning"
            assert row["quantity"] >= len(self.calls) + 1
            if self.calls:
                assert f"CARD-{len(self.calls)}" in row["card_code"]
        self.calls.append((software_id, days, label, username))
        if self.hook is not None:
            await self.hook()
        if self.failure is not None and len(self.calls) == self.fail_at:
            raise self.failure
        return Provisioned(
            card_code=f"CARD-{len(self.calls)}", card_mask="CARD…", days=days,
            software_id=software_id, remark=label,
        )

    async def revoke(self, card):
        self.revoked.append(card.card_code)
        return False, "公开接口无自动删卡，请人工处理卡密 " + card.card_code

    async def warmup(self, **kwargs):
        self.warmups += 1

    def health(self):
        return {"ok": True, "instances": [], "checked_at": 1.0, "error": ""}

    async def close(self):
        self.closed += 1


class FakeDeliveryClient:
    def __init__(self, db, account_id):
        self.db = db
        self.account_id = account_id
        self.sent = []
        self.confirmed = []
        self.finds = []
        self.failure = None
        self.confirm_result = (True, "SUCCESS")

    async def send_text_safe(self, chat_id, to_id, text):
        row = await self.db.fetch_one(
            "SELECT * FROM orders WHERE account_id = ? AND order_id = ?",
            (self.account_id, ORDER_ID),
        )
        assert row["content"] == text
        assert row["card_code"]
        if self.failure is not None:
            raise self.failure
        self.sent.append((chat_id, to_id, text))

    async def confirm_shipping(self, order_id):
        self.confirmed.append(order_id)
        return self.confirm_result

    async def find_order(self, order_id):
        self.finds.append(order_id)
        return None

    async def close(self):
        pass


async def build(db, *, provider=None, rule=None, legacy=None):
    account_id = await db.upsert_account("测试账号", "unb=synthetic; _m_h5_tk=synthetic_1")
    account = await db.get_account(account_id)
    await db.save_rule({**RULE, **(rule or {})})
    provider = provider or FakeProvider()
    legacy = legacy or FakeProvider(check_claim=False)
    provider.db, provider.account_id = db, account_id
    worker = AccountWorker(db, account, DeliveryEngine(db), legacy, None, provider)
    worker.client = FakeDeliveryClient(db, account_id)
    return worker, provider, legacy


async def decision(worker, msg, *, push=False):
    engine_method = worker.engine.decide if push else worker.engine.decide_order
    result = await engine_method(worker.account_id, msg)
    assert result.needs_provision
    return result


@pytest.mark.parametrize("days", [0, 7, 365])
@pytest.mark.parametrize("push", [False, True])
async def test_fixed_days_routes_both_triggers_and_keeps_legacy_idle(db, days, push):
    worker, provider, legacy = await build(db, rule={"fixed_days": days})
    msg = incoming()
    assert await worker._deliver(msg, await decision(worker, msg, push=push))
    assert provider.calls == [(INSTANCE, days, "测试买家#" + ORDER_ID, "测试买家")]
    assert legacy.calls == legacy.revoked == []
    row = (await db.list_orders())[0]
    assert row["status"] == "delivered"
    assert row["card_code"] == "CARD-1"
    assert row["duration_days"] == days
    assert len(worker.client.sent) == 1
    assert not (await worker.engine.decide_order(worker.account_id, incoming())).should_deliver


@pytest.mark.parametrize("mode,extra,expected_days", [
    ("per_amount", {"days_per_cny": 0.5}, 5),
    ("tiers", {"price_tiers": [{"price": 10.0, "days": 30, "label": "月卡"}]}, 30),
])
async def test_quantity_uses_unit_price_and_persists_every_card(db, mode, extra, expected_days):
    worker, provider, _ = await build(db, rule={"duration_mode": mode, **extra})
    msg = incoming(quantity=2, amount=20)
    assert await worker._deliver(msg, await decision(worker, msg))
    assert len(provider.calls) == 2
    assert [call[1] for call in provider.calls] == [expected_days, expected_days]
    row = (await db.list_orders())[0]
    assert row["quantity"] == 2
    assert row["card_code"] == "CARD-1\nCARD-2"
    assert all(card in row["content"] for card in ("CARD-1", "CARD-2"))


@pytest.mark.parametrize("rule,amount", [
    ({"fixed_days": 366}, 20),
    ({"duration_mode": "per_amount", "days_per_cny": 20}, 20),
    ({"duration_mode": "tiers", "price_tiers": [{"price": 1.0, "days": 7}]}, 20),
])
async def test_invalid_terms_fail_before_any_create(db, rule, amount):
    worker, provider, _ = await build(db, rule=rule)
    msg = incoming(amount=amount)
    assert not await worker._deliver(msg, await decision(worker, msg))
    assert provider.calls == []
    assert worker.client.sent == worker.client.confirmed == []


@pytest.mark.parametrize("reject", [False, True])
async def test_claim_rejection_or_storage_failure_has_zero_external_calls(db, monkeypatch, reject):
    worker, provider, _ = await build(db)
    msg = incoming()
    chosen = await decision(worker, msg)
    async def denied(**kwargs):
        if reject:
            raise OSError("synthetic claim write failure")
        return False
    monkeypatch.setattr(db, "mark_sending", denied)
    if reject:
        with pytest.raises(OSError, match="claim write"):
            await worker._deliver(msg, chosen)
    else:
        assert not await worker._deliver(msg, chosen)
    assert provider.calls == []
    assert worker.client.confirmed == worker.client.sent == []


async def test_two_workers_claim_same_order_before_creation(db):
    worker, provider, legacy = await build(db)
    other = AccountWorker(db, worker.account, DeliveryEngine(db), legacy, None, provider)
    other.client = FakeDeliveryClient(db, worker.account_id)
    msg1, msg2 = incoming(), incoming()
    d1, d2 = await asyncio.gather(decision(worker, msg1), decision(other, msg2))
    results = await asyncio.gather(worker._deliver(msg1, d1), other._deliver(msg2, d2))
    assert sorted(results) == [False, True]
    assert len(provider.calls) == 1
    assert len(worker.client.sent) + len(other.client.sent) == 1


@pytest.mark.parametrize("failure", [
    XXGKamiOutcomeUnknown("synthetic create timeout"),
    TimeoutError("synthetic raw timeout"),
    ValueError("synthetic malformed response"),
])
async def test_unknown_create_is_called_once_and_survives_restart(db, failure):
    provider = FakeProvider(failure=failure)
    worker, provider, _ = await build(db, provider=provider)
    msg = incoming()
    chosen = await decision(worker, msg)
    assert not await worker._deliver(msg, chosen)
    row = (await db.list_orders())[0]
    assert row["status"] == "xxgkami_unknown"
    assert "禁止自动重试" in row["detail"]
    reopened = Database(db.path)
    assert await reopened.delivered_order_exists(worker.account_id, ORDER_ID)
    assert not await reopened.mark_sending(account_id=worker.account_id, order_id=ORDER_ID)
    # 已保存的旧决策也不能绕过持久认领。
    assert not await worker._deliver(incoming(), chosen)
    assert len(provider.calls) == 1
    assert worker.client.sent == []


async def test_partial_batch_keeps_known_card_and_does_not_repeat(db):
    provider = FakeProvider(failure=XXGKamiOutcomeUnknown("synthetic second request timeout"), fail_at=2)
    worker, provider, _ = await build(db, provider=provider)
    msg = incoming(quantity=3)
    assert not await worker._deliver(msg, await decision(worker, msg))
    row = (await db.list_orders())[0]
    assert row["status"] == "xxgkami_unknown"
    assert row["card_code"] == "CARD-1"
    assert len(provider.calls) == 2
    assert worker.client.sent == []
    await db.record_order(account_id=worker.account_id, order_id=ORDER_ID, status="blocked",
                          content="", card_code="", detail="synthetic late audit")
    after = (await db.list_orders())[0]
    assert after["status"] == row["status"]
    assert after["card_code"] == row["card_code"]
    assert not (await worker.engine.decide_order(worker.account_id, incoming())).should_deliver


@pytest.mark.parametrize("persistent_failure", [False, True])
async def test_post_create_write_failure_stops_batch_and_never_recreates(db, monkeypatch, persistent_failure):
    worker, provider, _ = await build(db)
    original = db.record_order
    failures = 0
    async def reject_progress(**fields):
        nonlocal failures
        if provider.calls and (persistent_failure or failures == 0):
            failures += 1
            raise OSError("synthetic post-create storage failure")
        return await original(**fields)
    msg = incoming(quantity=2)
    chosen = await decision(worker, msg)
    with monkeypatch.context() as patch:
        patch.setattr(db, "record_order", reject_progress)
        assert not await worker._deliver(msg, chosen)
    assert len(provider.calls) == 1
    assert worker.client.sent == worker.client.confirmed == []
    row = (await db.list_orders())[0]
    assert row["status"] in {"xxgkami_unknown", "xxgkami_provisioning"}
    assert await Database(db.path).delivered_order_exists(worker.account_id, ORDER_ID)
    assert not await worker._deliver(incoming(), chosen)
    assert len(provider.calls) == 1


@pytest.mark.parametrize("phase", ["send", "confirm"])
async def test_unsent_cards_stay_recoverable_and_compensate_correct_provider(db, phase):
    worker, provider, legacy = await build(db)
    replacement = FakeProvider()
    async def switch_provider():
        worker.xxgkami_provisioner = replacement
    provider.hook = switch_provider
    if phase == "send":
        worker.client.failure = XianyuError("synthetic send lost")
    else:
        worker.client.confirm_result = (False, "ORDER_STATUS_ERROR")
    msg = incoming(quantity=2)
    assert not await worker._deliver(msg, await decision(worker, msg))
    row = (await db.list_orders())[0]
    assert row["status"] == ("xxgkami_unknown" if phase == "send" else "xxgkami_manual")
    assert row["card_code"] == "CARD-1\nCARD-2"
    assert "CARD-1" in row["content"] and "CARD-2" in row["content"]
    assert "人工处理" in row["detail"]
    assert provider.revoked == ([] if phase == "send" else ["CARD-1", "CARD-2"])
    assert legacy.revoked == replacement.revoked == []
    assert worker.client.sent == []
    assert await db.delivered_order_exists(worker.account_id, ORDER_ID)


async def test_ambiguous_send_transitions_xxgkami_claim_to_unknown(db):
    from app.client import SendOutcomeUnknown

    worker, provider, _ = await build(db)
    worker.client.failure = SendOutcomeUnknown("连接在写入后断开")
    msg = incoming()

    assert not await worker._deliver(msg, await decision(worker, msg))

    row = (await db.list_orders())[0]
    assert row["status"] == "xxgkami_unknown"
    assert "连接在写入后断开" in row["detail"]
    assert row["card_code"] == "CARD-1"
    assert provider.revoked == []
    assert await db.delivered_order_exists(worker.account_id, ORDER_ID)


async def test_sent_then_final_write_failure_preserves_card_and_blocks_replay(db, monkeypatch):
    worker, provider, _ = await build(db)
    original = db.record_order
    async def fail_final(**fields):
        if fields.get("status") == "delivered":
            raise OSError("synthetic delivered write failure")
        return await original(**fields)
    monkeypatch.setattr(db, "record_order", fail_final)
    msg = incoming()
    with pytest.raises(OSError, match="delivered write"):
        await worker._deliver(msg, await decision(worker, msg))
    assert len(worker.client.sent) == len(provider.calls) == 1
    row = (await db.list_orders())[0]
    assert row["status"] == "xxgkami_unknown"
    assert row["card_code"] == "CARD-1"
    assert not (await worker.engine.decide_order(worker.account_id, incoming())).should_deliver


async def test_cancelled_create_leaves_unknown_claim(db):
    worker, provider, _ = await build(db)
    started, never = asyncio.Event(), asyncio.Event()
    async def wait_on_create():
        started.set()
        await never.wait()
    provider.hook = wait_on_create
    msg = incoming()
    chosen = await decision(worker, msg)
    task = asyncio.create_task(worker._deliver(msg, chosen))
    await asyncio.wait_for(started.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(provider.calls) == 1
    assert (await db.list_orders())[0]["status"] == "xxgkami_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER_ID)


async def test_dry_run_does_not_create_claim_confirm_or_send(db, monkeypatch):
    worker, provider, legacy = await build(db)
    monkeypatch.setattr(settings, "dry_run", True)
    msg = incoming()
    assert not await worker._deliver(msg, await decision(worker, msg))
    assert provider.calls == legacy.calls == []
    assert worker.client.finds == worker.client.confirmed == worker.client.sent == []
    assert await db.list_orders() == []


@pytest.mark.parametrize("late_status", ["blocked", "upstream_failed", "send_failed"])
async def test_late_failure_cannot_downgrade_successful_xxgkami_order(db, late_status):
    worker, provider, _ = await build(db)
    msg = incoming()
    chosen = await decision(worker, msg)
    assert await worker._deliver(msg, chosen)
    before = (await db.list_orders())[0]
    await db.record_order(
        account_id=worker.account_id, order_id=ORDER_ID, status=late_status,
        card_code="", content="", detail="synthetic late failure",
    )
    after = (await db.list_orders())[0]
    assert after["status"] == "delivered"
    assert after["card_code"] == before["card_code"] == "CARD-1"
    assert after["content"] == before["content"]
    assert await db.delivered_order_exists(worker.account_id, ORDER_ID)
    # 配置恰在另一条旧决策开始前被清空，也不能把成功记录改成可重试。
    worker.xxgkami_provisioner = None
    assert not await worker._deliver(incoming(), chosen)
    assert (await db.list_orders())[0]["status"] == "delivered"
    assert len(provider.calls) == 1


async def test_legacy_send_failure_uses_captured_provider_during_reload(db):
    legacy = FakeProvider(check_claim=False)
    worker, xxgkami, legacy = await build(
        db, legacy=legacy, rule={"mode": "upstream", "auto_confirm": False}
    )
    replacement = FakeProvider(check_claim=False)
    async def switch_legacy_provider():
        worker.provisioner = replacement
    legacy.hook = switch_legacy_provider
    worker.client.failure = XianyuError("synthetic legacy send failure")
    msg = incoming()
    assert not await worker._deliver(msg, await decision(worker, msg))
    assert legacy.revoked == ["CARD-1"]
    assert replacement.revoked == xxgkami.revoked == []
    assert (await db.list_orders())[0]["status"] == "resource_cleanup_failed"
    assert await db.delivered_order_exists(worker.account_id, ORDER_ID)

async def test_concurrent_late_lookup_failure_cannot_clear_delivered_claim(db, monkeypatch):
    worker, provider, legacy = await build(db, rule={"duration_mode": "per_amount"})
    other = AccountWorker(db, worker.account, DeliveryEngine(db), legacy, None, provider)
    other.client = FakeDeliveryClient(db, worker.account_id)
    fast_msg, slow_msg = incoming(), incoming(amount=None)
    fast, slow = await asyncio.gather(decision(worker, fast_msg), decision(other, slow_msg))
    lookup_started, success_saved = asyncio.Event(), asyncio.Event()
    async def delayed_bad_order(order_id, **kwargs):
        lookup_started.set()
        await success_saved.wait()
        return {"priceVO": {"actualPayFee": "synthetic-invalid-amount"}}
    monkeypatch.setattr(other, "_find_order_cached", delayed_bad_order)
    late = asyncio.create_task(other._deliver(slow_msg, slow))
    try:
        await asyncio.wait_for(lookup_started.wait(), timeout=3)
        assert await worker._deliver(fast_msg, fast)
    finally:
        success_saved.set()
    assert not await asyncio.wait_for(late, timeout=3)
    row = (await db.list_orders())[0]
    assert row["status"] == "delivered"
    assert row["card_code"] == "CARD-1"
    assert row["detail"].startswith("小小怪卡密；")
    assert len(provider.calls) == len(worker.client.sent) == 1
    assert other.client.sent == []
    assert not await db.mark_sending(account_id=worker.account_id, order_id=ORDER_ID)

async def test_manager_health_reload_and_close_leave_legacy_provider_alone(db, monkeypatch):
    legacy, old, new = FakeProvider(check_claim=False), FakeProvider(), FakeProvider()
    manager = WorkerManager(db, legacy, old)
    worker = SimpleNamespace(provisioner=legacy, xxgkami_provisioner=old)
    manager.workers[1] = worker
    monkeypatch.setattr("app.runner.xxgkami_ready", lambda: True)
    monkeypatch.setattr("app.runner.XXGKamiProvisioner", lambda: new)
    await manager.reload_xxgkami()
    assert manager.xxgkami_provisioner is worker.xxgkami_provisioner is new
    assert worker.provisioner is manager.provisioner is legacy
    assert old.closed == new.warmups == 1
    assert legacy.closed == legacy.warmups == 0
    assert manager.xxgkami_health()["ok"] is True
    assert (await manager.check_xxgkami_health())["ok"] is True
    assert new.warmups == 2
    manager.workers.clear()
    await manager.stop_all()
    assert new.closed == legacy.closed == 1
    monkeypatch.setattr("app.runner.xxgkami_ready", lambda: False)
    await manager.reload_xxgkami()
    assert manager.xxgkami_provisioner is None
    assert manager.xxgkami_health()["ok"] is False

