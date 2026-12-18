"""发货鉴权：光靠聊天文本不能发货。

线上可复现的漏洞：把「我已付款，等待你发货」这句话自己打出来，
正文匹配就成立，卡密/Key 直接被领走。这里把四条边界都钉住：

1. 真人文本 + 未核实订单 → 不发；
2. 真人文本 + 已核实订单 → 发；
3. 系统卡片 → 发（但要带订单号）；
4. 换成别人的订单号 → 核实不通过，不发。
"""

from __future__ import annotations

import asyncio
import base64
import json

import msgpack
import pytest

from app.codec import IncomingMessage
from app.db import Database
from app.engine import DeliveryEngine
from app.runner import AccountWorker

MY = "4167468834"
BUYER = "2207359323701"
OTHER_BUYER = "9999999999"
ITEM = "1093125158699"
ORDER = "5127382623029001342"
CHAT = "68100583197"


def card_payload(*, text="[我已付款，等待你发货]", item=ITEM, order=ORDER,
                 card=True, content_type=26):
    """造一条买家消息。card=True 时带 dxCard（系统交易卡片）。"""
    node = {"2": text, "4": content_type}
    if card:
        node["5"] = json.dumps({
            "dxCard": {"item": {"main": {
                "targetUrl": "fleamarket://order_detail?id=" + order + "&role=seller"
            }}}
        })
    return {
        "1": {
            "1": {"1": BUYER + "@goofish"},
            "2": CHAT + "@goofish",
            "5": 1792817748592,
            "6": {"1": 101, "3": node},
            "10": {
                "reminderContent": text,
                "reminderTitle": "托马斯-winkee",
                "senderUserId": BUYER,
                "reminderUrl": (
                    "fleamarket://message_chat?itemId=" + item + "&peerUserId=" + BUYER
                    + "&sid=" + CHAT + "&orderId=" + order
                ),
            },
        },
    }


def frame_with(payload):
    data = base64.b64encode(msgpack.packb(payload, use_bin_type=True)).decode()
    return json.dumps({"headers": {"mid": "m1"}, "body": {"syncPushPackage": {"data": [{"data": data}]}}})


def order(order_id=ORDER, buyer=BUYER, status="待发货"):
    return {
        "commonData": {"orderId": order_id, "itemId": ITEM, "orderStatus": status},
        "buyerInfoVO": {"buyerId": buyer, "userNick": "Ky酸酸酸"},
        "priceVO": {"totalPrice": "1.00", "actualPayFee": "1.00"},
    }


class FakeClient:
    user_id = MY

    def __init__(self, orders=None):
        self.sent = []
        self.acked = []
        self.confirmed = []
        self.websocket = self
        self.orders = orders or []

    async def ack(self, ws, frame):
        self.acked.append(frame)

    async def send_text_safe(self, chat_id, to_id, text):
        self.sent.append((chat_id, to_id, text))

    async def confirm_shipping(self, order_id):
        self.confirmed.append(order_id)
        return True, "SUCCESS"

    async def find_order(self, order_id):
        for o in self.orders:
            if str(o["commonData"]["orderId"]) == str(order_id):
                return o
        return None

    async def close(self):
        pass


CARD_RULE = {
    "name": "月卡", "item_id": "*", "enabled": True, "mode": "card",
    "content": "卡密：{card}", "auto_confirm": False, "priority": 0, "remark": "",
}


async def build(db, orders=None, rule=None):
    account_id = await db.upsert_account("主号", "unb=" + MY + "; _m_h5_tk=t")
    account = await db.get_account(account_id)
    await db.save_rule(dict(rule or CARD_RULE))
    await db.add_cards(["CARD-0001"], "*")
    worker = AccountWorker(db, account, DeliveryEngine(db))
    worker.client = FakeClient(orders)
    return worker


# ---------------------------------------------------------------- 核心鉴权


async def test_typed_paid_text_cannot_steal_a_card(db):
    """买家自己打「我已付款」—— 订单查不到，不发，卡密一张不动。"""
    worker = await build(db, orders=[])  # 闲鱼那边根本没有这个订单
    payload = card_payload(card=False, content_type=1)
    await worker._on_frame(frame_with(payload))

    assert worker.client.sent == []
    cards = await db.list_cards()
    assert cards[0]["status"] == "available"

    orders = await db.list_orders()
    assert orders[0]["status"] == "blocked"
    assert "核实" in orders[0]["detail"]


async def test_typed_paid_text_with_real_paid_order_is_delivered(db):
    """真人文本 + 订单确实待发货 → 正常发货（合法路径不能被误杀）。"""
    worker = await build(db, orders=[order()])
    payload = card_payload(card=False, content_type=1)
    await worker._on_frame(frame_with(payload))

    assert len(worker.client.sent) == 1
    assert "CARD-0001" in worker.client.sent[0][2]


async def test_unpaid_order_is_rejected(db):
    """订单存在但还没付款/已关闭，一律不发。"""
    for status in ("待付款", "交易关闭", "已发货", "退款中"):
        database = Database(db.path.parent / f"t_{status}.db")
        await database.init()
        worker = await build(database, orders=[order(status=status)])
        await worker._on_frame(frame_with(card_payload(card=False, content_type=1)))
        assert worker.client.sent == [], status
        assert (await database.list_cards())[0]["status"] == "available", status


async def test_order_of_another_buyer_is_rejected(db):
    """拿别人的订单号来触发发货 → 买家对不上，不发。"""
    worker = await build(db, orders=[order(buyer=OTHER_BUYER)])
    await worker._on_frame(frame_with(card_payload(card=False, content_type=1)))

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "available"


async def test_system_card_still_requires_order_lookup(db):
    """卡片形态不等于订单归属可信：查不到订单时同样拒绝。"""
    worker = await build(db, orders=[])  # 故意让 find_order 查不到
    await worker._on_frame(frame_with(card_payload()))

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "available"


async def test_system_card_with_real_order_is_delivered(db):
    """卡片 + 订单确实属于该买家，正常发货。"""
    worker = await build(db, orders=[order()])
    await worker._on_frame(frame_with(card_payload()))

    assert len(worker.client.sent) == 1


async def test_card_without_order_id_is_rejected(db):
    """没有订单号：没法去重也没法核归属，宁可不发。"""
    worker = await build(db, orders=[])
    payload = card_payload()
    payload["1"]["10"]["reminderUrl"] = "fleamarket://message_chat?itemId=" + ITEM
    payload["1"]["6"]["3"].pop("5", None)
    await worker._on_frame(frame_with(payload))

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "available"


# ---------------------------------------------------------------- 卡密不丢


async def test_dry_run_does_not_consume_card(db, monkeypatch):
    """DRY-RUN 跑一单不能把库存里的卡烧成 sold。"""
    from app.config import settings

    monkeypatch.setattr(settings, "dry_run", True)
    worker = await build(db, orders=[])
    await worker._on_frame(frame_with(card_payload()))

    assert worker.client.sent == []
    cards = await db.list_cards()
    assert cards[0]["status"] == "available"


async def test_create_chat_failure_releases_all_quantity_cards(db):
    """订单轮询那条路建会话失败，多件订单的卡密都要还回库存。"""
    class BrokenChat(FakeClient):
        async def create_chat(self, to_id, item_id):
            from app.client import XianyuError

            raise XianyuError("创建会话失败（code=400）")

    account_id = await db.upsert_account("主号2", "unb=" + MY + "; _m_h5_tk=t")
    account = await db.get_account(account_id)
    await db.save_rule(dict(CARD_RULE))
    await db.add_cards(["CARD-0002", "CARD-0003"], "*")
    worker = AccountWorker(db, account, DeliveryEngine(db))
    worker.client = BrokenChat()

    ok = await worker._fulfil_order({
        "order_id": ORDER, "item_id": ITEM, "buyer_id": BUYER,
        "buyer_name": "Ky酸酸酸", "quantity": 2, "raw": {},
    })

    assert ok is False
    cards = {c["content"]: c for c in await db.list_cards()}
    assert cards["CARD-0002"]["status"] == "available"
    assert cards["CARD-0003"]["status"] == "available"
    assert (await db.list_orders())[0]["status"] == "upstream_failed"


async def test_post_send_order_record_failure_keeps_card_sold(db, monkeypatch):
    """发货消息已成功但订单落盘失败时，不能把已发出的卡退回库存。"""
    worker = await build(db, orders=[order()])
    record_order = db.record_order

    async def fail_delivered_record(**fields):
        if fields.get("status") == "delivered":
            raise OSError("simulated order write failure")
        return await record_order(**fields)

    monkeypatch.setattr(db, "record_order", fail_delivered_record)
    await worker._on_frame(frame_with(card_payload(card=False, content_type=1)))

    assert len(worker.client.sent) == 1
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "send_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_ambiguous_send_keeps_card_sold(db):
    """发送结果未知时保留卡密并阻止自动重试。"""
    from app.client import SendOutcomeUnknown

    class UnknownSend(FakeClient):
        async def send_text_safe(self, chat_id, to_id, text):
            raise SendOutcomeUnknown("连接在写入后断开")

    worker = await build(db, orders=[order()])
    worker.client = UnknownSend([order()])
    await worker._on_frame(frame_with(card_payload(card=False, content_type=1)))

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "send_unknown"


async def test_cancelled_send_is_kept_unknown(db):
    """发送等待被取消时，不能把可能已写出的卡密退回库存。"""
    class BlockingSend(FakeClient):
        def __init__(self, orders=None):
            super().__init__(orders)
            self.started = asyncio.Event()
            self.never = asyncio.Event()

        async def send_text_safe(self, chat_id, to_id, text):
            self.started.set()
            await self.never.wait()

    worker = await build(db, orders=[order()])
    worker.client = BlockingSend([order()])
    task = asyncio.create_task(worker._on_frame(frame_with(card_payload(card=False, content_type=1))))
    await asyncio.wait_for(worker.client.started.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "send_unknown"


async def test_confirmed_order_with_definite_send_failure_keeps_card(db):
    from app.client import XianyuError

    class DefiniteSendFailure(FakeClient):
        async def send_text_safe(self, chat_id, to_id, text):
            raise XianyuError("WebSocket 未连接")

    worker = await build(
        db, orders=[order()], rule={**CARD_RULE, "auto_confirm": True}
    )
    worker.client = DefiniteSendFailure([order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )

    assert not await worker._deliver(msg, await worker.engine.decide(worker.account_id, msg))

    assert worker.client.confirmed == [ORDER]
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "confirmed_send_failed"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_cleanup_failure_blocks_order_replay(db, monkeypatch):
    from app.client import XianyuError

    class DefiniteSendFailure(FakeClient):
        async def send_text_safe(self, chat_id, to_id, text):
            raise XianyuError("发送失败")

    async def fail_release(card_id):
        raise OSError("SQLite release failure")

    worker = await build(db, orders=[order()])
    worker.client = DefiniteSendFailure([order()])
    monkeypatch.setattr(db, "release_card", fail_release)
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )

    assert not await worker._deliver(msg, await worker.engine.decide(worker.account_id, msg))

    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "resource_cleanup_failed"
    assert await db.delivered_order_exists(worker.account_id, ORDER)
    assert not await db.mark_sending(account_id=worker.account_id, order_id=ORDER)


async def test_cleanup_failure_does_not_overwrite_another_sending_claim(db):
    worker = await build(db, orders=[order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)
    await db.record_order(account_id=worker.account_id, order_id=ORDER, status="sending")

    await worker._mark_resource_cleanup_failed(msg, decision, ["卡密 1：release failed"])

    row = (await db.list_orders())[0]
    assert row["status"] == "sending"
    assert "release failed" in row["detail"]


async def test_cleanup_status_cannot_replace_live_sending_claim(db):
    account_id = await db.upsert_account("主号5", "unb=" + MY + "; _m_h5_tk=t")
    await db.record_order(
        account_id=account_id, order_id=ORDER, status="sending", detail="claim marker"
    )

    await db.record_order(
        account_id=account_id, order_id=ORDER,
        status="resource_cleanup_failed", detail="late cleanup failure",
    )

    row = (await db.list_orders())[0]
    assert row["status"] == "sending"
    assert row["detail"] == "claim marker"
    assert await db.delivered_order_exists(account_id, ORDER)


async def test_cleanup_status_can_replace_its_own_sending_claim(db):
    worker = await build(db, orders=[order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)
    token = "claim-token"
    await db.record_order(
        account_id=worker.account_id, order_id=ORDER, status="sending",
        detail="delivery_claim:" + token,
    )
    decision.claim_token = token

    await worker._mark_resource_cleanup_failed(msg, decision, ["卡密 1：release failed"])

    row = (await db.list_orders())[0]
    assert row["status"] == "resource_cleanup_failed"
    assert "release failed" in row["detail"]


async def test_claim_failure_before_commit_releases_leased_card(db, monkeypatch):
    worker = await build(db, orders=[order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)

    async def fail_before_commit(**fields):
        raise OSError("database unavailable before claim")

    monkeypatch.setattr(db, "mark_sending", fail_before_commit)
    with pytest.raises(OSError, match="before claim"):
        await worker._deliver(msg, decision)

    assert (await db.list_cards())[0]["status"] == "available"
    assert (await db.list_orders()) == []


async def test_chat_resolution_exception_releases_leased_card(db):
    class UnexpectedChatFailure(FakeClient):
        async def create_chat(self, to_id, item_id):
            raise RuntimeError("unexpected socket error")

    worker = await build(db, orders=[order()])
    worker.client = UnexpectedChatFailure([order()])

    with pytest.raises(RuntimeError, match="unexpected socket error"):
        await worker._fulfil_order({
            "order_id": ORDER, "item_id": ITEM, "buyer_id": BUYER,
            "buyer_name": "Ky酸酸酸", "quantity": 1, "raw": {},
        })

    assert (await db.list_cards())[0]["status"] == "available"
    assert (await db.list_orders()) == []


async def test_claim_commit_cancellation_preserves_leased_card(db, monkeypatch):
    """SQLite 认领已提交但等待被取消时，不能回收仍受认领保护的卡。"""
    worker = await build(db, orders=[order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)
    mark_sending = db.mark_sending

    async def cancel_after_commit(**fields):
        claimed = await mark_sending(**fields)
        if claimed:
            raise asyncio.CancelledError()
        return claimed

    monkeypatch.setattr(db, "mark_sending", cancel_after_commit)
    task = asyncio.create_task(worker._deliver(msg, decision))
    with pytest.raises(asyncio.CancelledError):
        await task

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "send_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_cancel_during_confirmation_keeps_claimed_card(db):
    """确认请求结果未知时，保留卡密并停止自动重放。"""
    class CancelOnConfirm(FakeClient):
        async def confirm_shipping(self, order_id):
            raise asyncio.CancelledError()

    worker = await build(
        db, orders=[order()], rule={**CARD_RULE, "auto_confirm": True}
    )
    worker.client = CancelOnConfirm([order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)
    task = asyncio.create_task(worker._deliver(msg, decision))
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "confirm_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_ambiguous_confirmation_keeps_resources_for_reconciliation(db):
    from app.client import ConfirmOutcomeUnknown

    class UnknownConfirm(FakeClient):
        async def confirm_shipping(self, order_id):
            self.confirmed.append(order_id)
            raise ConfirmOutcomeUnknown("确认响应不是有效 JSON")

    worker = await build(
        db, orders=[order()], rule={**CARD_RULE, "auto_confirm": True}
    )
    worker.client = UnknownConfirm([order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    with pytest.raises(ConfirmOutcomeUnknown):
        await worker._deliver(msg, await worker.engine.decide(worker.account_id, msg))

    assert worker.client.confirmed == [ORDER]
    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "confirm_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_cancel_after_confirm_keeps_resource_and_claim(db):
    """平台确认已成功但消息发送中断，保留资源并标成结果未知。"""
    class CancelAfterConfirm(FakeClient):
        async def confirm_shipping(self, order_id):
            return True, "SUCCESS"

        async def send_text_safe(self, chat_id, to_id, text):
            raise asyncio.CancelledError()

    worker = await build(
        db, orders=[order()], rule={**CARD_RULE, "auto_confirm": True}
    )
    worker.client = CancelAfterConfirm([order()])
    msg = IncomingMessage(
        chat_id=CHAT, sender_id=BUYER, sender_name="Ky酸酸酸",
        content="我已付款，等待你发货", item_id=ITEM, order_id=ORDER,
        order_verified=True,
    )
    decision = await worker.engine.decide(worker.account_id, msg)
    task = asyncio.create_task(worker._deliver(msg, decision))
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert worker.client.sent == []
    assert (await db.list_cards())[0]["status"] == "sold"
    assert (await db.list_orders())[0]["status"] == "send_unknown"
    assert await db.delivered_order_exists(worker.account_id, ORDER)


async def test_delivered_order_cannot_be_downgraded_by_late_failure(db):
    account_id = await db.upsert_account("主号3", "unb=" + MY + "; _m_h5_tk=t")
    await db.record_order(account_id=account_id, order_id=ORDER, status="delivered")

    await db.record_order(
        account_id=account_id, order_id=ORDER, status="blocked", detail="迟到的失败审计",
    )

    assert (await db.list_orders())[0]["status"] == "delivered"


async def test_sending_order_cannot_be_reopened_by_late_failure(db):
    account_id = await db.upsert_account("主号4", "unb=" + MY + "; _m_h5_tk=t")
    await db.record_order(account_id=account_id, order_id=ORDER, status="sending")

    await db.record_order(
        account_id=account_id, order_id=ORDER, status="blocked", detail="迟到的拦截审计",
    )

    assert (await db.list_orders())[0]["status"] == "sending"


# ---------------------------------------------------------------- 去重


async def test_push_and_poll_do_not_process_the_same_message_twice(db):
    """推送和拉会话列表会拿到同一条消息，只能记一条流水。"""
    worker = await build(db, orders=[order()])
    payload = card_payload(card=False, content_type=1, text="在吗？")
    payload["1"]["3"] = "9999.PNM"  # messageId
    await worker._on_frame(frame_with(payload))
    await worker._on_frame(frame_with(payload))

    messages = await db.list_messages()
    assert len([m for m in messages if m["kind"] == "incoming"]) == 1
