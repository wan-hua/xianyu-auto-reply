"""账号池：文件解析、原子分配/回滚、买家链接与发货联动。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.account_pool import MAX_ACCOUNTS, parse_accounts
from app.client import XianyuError
from app.codec import IncomingMessage
from app.config import settings
from app.db import Database
from app.engine import DeliveryEngine, parse_price_tiers
from app.runner import AccountWorker
from app.web import create_app

ACCOUNTS = [
    {
        "uin": "10001",
        "password": "p1",
        "device_id": "dev-1",
        "reg_time": 1700000000,
        "token": "tok-1",
        "ticket": "ticket-1",
        "s2_sign": "s2-1",
    },
    {
        "uin": "10002",
        "password": "p2",
        "device_id": "dev-2",
        "reg_time": "1700000100",
        "token": "tok-2",
    },
]

ORDER = {
    "commonData": {
        "orderId": "2503688126356636370",
        "orderStatus": "待发货",
        "buyerInfoVO": {"userNick": "买家小王"},
    },
    "priceVO": {"actualPayFee": "20.00", "auctionPrice": "10.00", "buyNum": "2"},
}


class FakeClient:
    user_id = "2202640918079"

    def __init__(self, order: dict | None = None, fail_send: bool = False) -> None:
        self.order = order
        self.fail_send = fail_send
        self.sent: list[tuple[str, str, str]] = []
        self.confirmed: list[str] = []

    async def send_text_safe(self, chat_id, to_id, text):
        if self.fail_send:
            raise XianyuError("发送失败")
        self.sent.append((chat_id, to_id, text))

    async def confirm_shipping(self, order_id):
        self.confirmed.append(order_id)
        return True, "SUCCESS"

    async def find_order(self, order_id):
        return self.order

    async def close(self):
        pass


class StubManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def sync(self) -> None:
        pass

    async def stop_all(self) -> None:
        pass

    def status(self) -> list[dict[str, Any]]:
        return []

    def k2018_health(self) -> dict[str, Any]:
        return {"ok": None, "error": "", "checked_at": 0.0, "instances": []}

    async def check_k2018_health(self) -> dict[str, Any]:
        return {"ok": True, "error": "", "checked_at": 1.0, "instances": []}


ACCOUNT_RULE = {
    "name": "账号池测试",
    "item_id": "*",
    "enabled": True,
    "mode": "accounts",
    "content": "你好{buyer}，专属账号链接：{link}\n共 {quantity} 个账号，{days} 天内有效。",
    "auto_confirm": True,
    "priority": 0,
    "remark": "",
}


async def _worker(db: Database, *, fail_send: bool = False) -> tuple[AccountWorker, int]:
    account_id = await db.upsert_account("主号", "unb=2202640918079; _m_h5_tk=t_1")
    account = await db.get_account(account_id)
    assert account is not None
    worker = AccountWorker(db, account, DeliveryEngine(db), None)
    worker.client = FakeClient(ORDER, fail_send=fail_send)
    return worker, account_id


def _message() -> IncomingMessage:
    return IncomingMessage(
        chat_id="chat-1",
        sender_id="3149637063",
        sender_name="买家小王",
        content="我已付款，等待你发货",
        item_id="900052644277",
        order_id="2503688126356636370",
        order_verified=True,
        quantity=2,
    )


async def _seed_rule_and_accounts(db: Database) -> None:
    await db.save_rule(ACCOUNT_RULE)
    added, skipped = await db.add_accounts(ACCOUNTS, item_id="900052644277")
    assert (added, skipped) == (2, 0)


def test_large_jsonl_import_respects_limit_and_keeps_late_errors():
    rows = [
        json.dumps({"uin": f"u{index}", "password": "p"})
        for index in range(MAX_ACCOUNTS + 1)
    ]
    rows.append("{not-json")

    parsed = parse_accounts("\n".join(rows))

    assert len(parsed.accounts) == MAX_ACCOUNTS
    assert parsed.accounts[-1]["uin"] == f"u{MAX_ACCOUNTS - 1}"
    assert parsed.errors[0].startswith(f"第 {MAX_ACCOUNTS + 2} 行 JSON 解析失败")
    assert parsed.errors[1] == f"超过单次导入上限 {MAX_ACCOUNTS} 条，后面的已忽略"


def test_parse_json_wrapper_and_jsonl_and_text():
    wrapped = parse_accounts(json.dumps({"accounts": ACCOUNTS}, ensure_ascii=False))
    assert wrapped.ok and len(wrapped.accounts) == 2
    assert wrapped.accounts[1]["reg_time"] == 1700000100

    jsonl = parse_accounts("\n".join(json.dumps(a, ensure_ascii=False) for a in ACCOUNTS))
    assert jsonl.ok and [a["uin"] for a in jsonl.accounts] == ["10001", "10002"]

    text = parse_accounts("账号----密码\n10001----p1\n10002|p2\n")
    assert text.ok and [a["uin"] for a in text.accounts] == ["10001", "10002"]

    bad = parse_accounts("只有一行没有分隔符")
    assert not bad.ok and bad.errors


async def test_allocate_is_atomic_and_release_restores_accounts(db: Database):
    await _seed_rule_and_accounts(db)

    allocation = await db.allocate_accounts("900052644277", "order-1", "buyer-1", 2, 10)
    assert allocation is not None
    assert allocation.order_id == "order-1"
    assert [a["uin"] for a in allocation.accounts] == ["10001", "10002"]
    assert len(allocation.token) > 20

    assigned = await db.list_account_pool("assigned")
    assert len(assigned) == 2
    assert all(row["link_token"] == allocation.token for row in assigned)
    assert await db.allocate_accounts("900052644277", "order-2", "buyer-2", 1, 10) is None

    restored = await db.release_account_link(allocation.token)
    assert restored == 2
    assert await db.get_account_link(allocation.token) is None
    assert len(await db.list_account_pool("available")) == 2


def test_parse_price_tiers_keeps_account_count():
    tiers = parse_price_tiers([
        {"sku_id": "a", "label": "1个", "price": 0.5, "days": 1, "accounts": 1},
        {"sku_id": "b", "label": "10个", "price": 5.0, "days": 1, "accounts": 10},
    ])
    assert [t["accounts"] for t in tiers] == [1, 10]
    assert all(t["days"] == 1 for t in tiers)


async def test_allocate_cancellation_after_commit_restores_accounts(db: Database, monkeypatch):
    await _seed_rule_and_accounts(db)
    original_connect = db.connect
    first_connection = True

    class CancelAfterCommit:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def commit(self):
            await self.connection.commit()
            raise asyncio.CancelledError()

    async def connect():
        nonlocal first_connection
        connection = await original_connect()
        if first_connection:
            first_connection = False
            return CancelAfterCommit(connection)
        return connection

    monkeypatch.setattr(db, "connect", connect)
    with pytest.raises(asyncio.CancelledError):
        await db.allocate_accounts("900052644277", "order-cancel", "buyer-1", 2, 10)

    assert await db.list_account_links() == []
    assert len(await db.list_account_pool("available")) == 2


async def test_take_card_cancellation_after_commit_releases_selected_card(
    db: Database, monkeypatch
):
    await db.add_cards(["CARD-CANCEL"], "*")
    original_connect = db.connect
    first_connection = True

    class CancelAfterCommit:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def commit(self):
            await self.connection.commit()
            raise asyncio.CancelledError()

    async def connect():
        nonlocal first_connection
        connection = await original_connect()
        if first_connection:
            first_connection = False
            return CancelAfterCommit(connection)
        return connection

    monkeypatch.setattr(db, "connect", connect)
    with pytest.raises(asyncio.CancelledError):
        await db.take_card("*", "order-cancel", "buyer-1")

    cards = await db.list_cards()
    assert len(cards) == 1
    assert cards[0]["status"] == "available"


async def test_account_delivery_uses_sku_account_count(db: Database):
    accounts = [
        {"uin": f"300{i:02d}", "password": f"p{i}", "token": f"t{i}"}
        for i in range(10)
    ]
    added, skipped = await db.add_accounts(accounts, item_id="900052644277")
    assert (added, skipped) == (10, 0)

    worker, _ = await _worker(db)
    worker.client.order = {
        "commonData": {
            "orderId": "2503688126356636370",
            "orderStatus": "待发货",
            "buyerInfoVO": {"userNick": "买家小王"},
        },
        "itemVO": {"itemInfoLines": [{"key": "规格", "value": "10个"}]},
        "priceVO": {"totalPrice": "5.00", "auctionPrice": "5.00", "buyNum": "1"},
    }
    rule = dict(ACCOUNT_RULE)
    rule["price_tiers"] = [
        {"sku_id": "a", "label": "1个", "price": 0.5, "days": 1, "accounts": 1},
        {"sku_id": "b", "label": "10个", "price": 5.0, "days": 1, "accounts": 10},
    ]
    msg = _message()
    msg.quantity = 1

    prepared = await worker._prepare_accounts(msg, rule)
    assert prepared is not None
    allocation, _amount, days, content = prepared
    assert len(allocation.accounts) == 10
    assert msg.quantity == 10
    assert days == settings.account_link_ttl_days
    assert "共 10 个账号" in content
    assert len(await db.list_account_pool("available")) == 0


async def test_account_delivery_uses_one_account_for_one_sku(db: Database):
    added, skipped = await db.add_accounts(
        [{"uin": "40001", "password": "p1", "token": "t1"}],
        item_id="900052644277",
    )
    assert (added, skipped) == (1, 0)

    worker, _ = await _worker(db)
    worker.client.order = {
        "commonData": {
            "orderId": "2503688126356636370",
            "orderStatus": "待发货",
            "buyerInfoVO": {"userNick": "买家小王"},
        },
        "itemVO": {"itemInfoLines": [{"key": "规格", "value": "1个"}]},
        "priceVO": {"totalPrice": "0.50", "auctionPrice": "0.50", "buyNum": "1"},
    }
    rule = dict(ACCOUNT_RULE)
    rule["price_tiers"] = [
        {"sku_id": "a", "label": "1个", "price": 0.5, "days": 1, "accounts": 1},
        {"sku_id": "b", "label": "10个", "price": 5.0, "days": 1, "accounts": 10},
    ]
    msg = _message()
    msg.quantity = 1

    prepared = await worker._prepare_accounts(msg, rule)
    assert prepared is not None
    allocation, _amount, _days, content = prepared
    assert len(allocation.accounts) == 1
    assert msg.quantity == 1
    assert "共 1 个账号" in content


async def test_purge_expired_link_deletes_accounts(db: Database):
    await _seed_rule_and_accounts(db)
    allocation = await db.allocate_accounts("900052644277", "order-1", "buyer-1", 2, 10)
    assert allocation is not None
    await db.execute(
        "UPDATE account_links SET expires_at = '2000-01-01 00:00:00' WHERE token = ?",
        (allocation.token,),
    )

    counts = await db.purge_expired_account_links()
    assert counts == {"links": 1, "accounts": 2}
    assert await db.list_account_pool() == []
    assert await db.list_account_links() == []


async def test_account_delivery_keeps_link_after_success(db: Database):
    await _seed_rule_and_accounts(db)
    worker, account_id = await _worker(db)
    msg = _message()
    decision = await DeliveryEngine(db).decide_order(account_id, msg)
    assert decision.action == "accounts"
    assert decision.quantity == 2

    assert await worker._deliver_once_inner(msg, decision) is True
    assert len(worker.client.sent) == 1
    text = worker.client.sent[0][2]
    assert "/a/" in text
    assert "共 2 个账号" in text

    # 发送成功后链接必须仍在，且不能被后续异常回滚
    assert decision.account_token is None
    links = await db.list_account_links()
    assert len(links) == 1
    assert links[0]["account_count"] == 2
    assigned = await db.list_account_pool("assigned")
    assert len(assigned) == 2
    orders = await db.list_orders(10)
    assert orders[0]["status"] == "delivered"
    assert "账号池链接" in str(orders[0]["detail"])


async def test_cancel_after_account_allocation_commit_releases_link(db: Database, monkeypatch):
    await _seed_rule_and_accounts(db)
    worker, account_id = await _worker(db)
    msg = _message()
    decision = await DeliveryEngine(db).decide_order(account_id, msg)
    allocate_accounts = db.allocate_accounts

    async def commit_then_cancel(*args, **kwargs):
        allocation = await allocate_accounts(*args, **kwargs)
        if allocation is not None:
            raise asyncio.CancelledError()
        return allocation

    monkeypatch.setattr(db, "allocate_accounts", commit_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await worker._deliver(msg, decision)

    assert await db.list_account_links() == []
    assert len(await db.list_account_pool("available")) == 2
    assert await db.list_account_pool("assigned") == []


async def test_account_ambiguous_send_keeps_link_and_blocks_replay(db: Database):
    from app.client import SendOutcomeUnknown

    await _seed_rule_and_accounts(db)
    worker, account_id = await _worker(db)
    worker.client.fail_send = False
    async def unknown_send(chat_id, to_id, text):
        raise SendOutcomeUnknown("连接在写入后断开")
    worker.client.send_text_safe = unknown_send
    msg = _message()
    decision = await DeliveryEngine(db).decide_order(account_id, msg)

    assert await worker._deliver(msg, decision) is False

    assert len(await db.list_account_links()) == 1
    assert len(await db.list_account_pool("assigned")) == 2
    assert decision.account_token is None
    assert (await db.list_orders(10))[0]["status"] == "send_unknown"
    assert await db.delivered_order_exists(account_id, msg.order_id)


async def test_account_send_failure_after_confirm_keeps_account_link_for_recovery(db: Database):
    await _seed_rule_and_accounts(db)
    worker, account_id = await _worker(db, fail_send=True)
    msg = _message()
    decision = await DeliveryEngine(db).decide_order(account_id, msg)

    assert await worker._deliver(msg, decision) is False
    assert len(await db.list_account_links()) == 1
    assert len(await db.list_account_pool("assigned")) == 2
    assert decision.account_token is None
    row = (await db.list_orders(10))[0]
    assert row["status"] == "confirmed_send_failed"
    assert await db.delivered_order_exists(account_id, msg.order_id)


async def test_account_render_failure_releases_accounts(db: Database, monkeypatch):
    await _seed_rule_and_accounts(db)
    worker, _ = await _worker(db)
    rule = (await db.list_rules())[0]

    def boom(*args, **kwargs):
        raise RuntimeError("render exploded")

    monkeypatch.setattr("app.runner.render", boom)
    assert await worker._prepare_accounts(_message(), rule) is None
    assert await db.list_account_links() == []
    assert len(await db.list_account_pool("available")) == 2
    orders = await db.list_orders(10)
    assert orders[0]["status"] == "account_failed"
    assert "渲染失败" in str(orders[0]["detail"])


@pytest.fixture()
async def web_client(db: Database, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "")
    app = create_app(db=db, manager=StubManager(db))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        async with app.router.lifespan_context(app):
            yield client


async def test_public_account_page_and_downloads(web_client, db: Database):
    await _seed_rule_and_accounts(db)
    allocation = await db.allocate_accounts("900052644277", "order-1", "buyer-1", 2, 10)
    assert allocation is not None
    token = allocation.token

    page = await web_client.get(f"/a/{token}")
    assert page.status_code == 200
    assert "10001" in page.text and "10002" in page.text
    assert "id=\"credentials\"" not in page.text
    assert "凭证" not in page.text
    assert "no-store" in page.headers["cache-control"]
    assert page.headers["x-robots-tag"].startswith("noindex")

    data = await web_client.get(f"/a/{token}/data")
    assert data.status_code == 200
    assert data.json()["count"] == 2

    one = await web_client.get(f"/a/{token}/download?index=0")
    assert one.status_code == 200
    assert "attachment" in one.headers["content-disposition"]
    assert json.loads(one.text)["uin"] == "10001"

    every = await web_client.get(f"/a/{token}/download/all")
    assert every.status_code == 200
    assert "jsonl" in every.headers["content-disposition"]
    assert len([line for line in every.text.splitlines() if line.strip()]) == 2

    assert (await web_client.get("/a/not-a-real-token")).status_code == 404
    assert (await web_client.get(f"/a/{token}/download?index=9")).status_code == 400


async def test_expired_public_link_returns_410(web_client, db: Database):
    await _seed_rule_and_accounts(db)
    allocation = await db.allocate_accounts("900052644277", "order-1", "buyer-1", 1, 10)
    assert allocation is not None
    await db.execute(
        "UPDATE account_links SET expires_at = '2000-01-01 00:00:00' WHERE token = ?",
        (allocation.token,),
    )

    res = await web_client.get(f"/a/{allocation.token}")
    assert res.status_code == 410
    assert "过期" in res.text
