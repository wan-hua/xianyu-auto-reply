"""请求-响应关联（dispatch / _request / create_chat）。

背景：websockets 不允许两个协程同时 recv。
订单触发的发货需要 create_chat 拿会话 ID，而回包和普通推送走同一条流，
所以必须由收帧主循环 dispatch 回包，不能在业务代码里另起 recv。
之前正是这里报了 cannot call recv while another coroutine is already running recv。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.client import (
    ConfirmOutcomeUnknown,
    OrderScanIncomplete,
    SendOutcomeUnknown,
    XianyuClient,
    XianyuError,
)


class FakeWS:
    """假的 WebSocket：记录发出的帧，可手工注入回包。"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, payload: str):
        self.sent.append(json.loads(payload))

    async def close(self):
        pass


def make_client() -> XianyuClient:
    client = XianyuClient("unb=1; _m_h5_tk=tok_1")
    client.websocket = FakeWS()
    return client


async def test_dispatch_resolves_pending_future():
    client = make_client()
    future = asyncio.get_running_loop().create_future()
    client._pending["mid-1"] = future

    consumed = client.dispatch({"headers": {"mid": "mid-1"}, "code": 200, "body": {}})
    assert consumed is True
    assert future.result()["code"] == 200


async def test_dispatch_ignores_unknown_mid():
    client = make_client()
    assert client.dispatch({"headers": {"mid": "nope"}}) is False


async def test_dispatch_ignores_frame_without_mid():
    client = make_client()
    assert client.dispatch({"body": {}}) is False


async def test_note_sid_only_records_first():
    client = make_client()
    client.note_sid({"headers": {"sid": "abc"}})
    client.note_sid({"headers": {"sid": "def"}})
    assert client.sid == "abc"


async def test_request_times_out():
    client = make_client()
    frame = {"headers": {"mid": "m-timeout"}, "lwp": "/x"}
    with pytest.raises(XianyuError):
        await client._request(frame, timeout=0.05)


async def test_request_requires_connection():
    client = XianyuClient("unb=1; _m_h5_tk=t")
    with pytest.raises(XianyuError):
        await client._request({"headers": {"mid": "m"}}, timeout=0.1)


async def _responder(client: XianyuClient, body: dict, code: int = 200):
    """等请求发出去，再注入回包（模拟主循环 dispatch）。"""
    for _ in range(100):
        await asyncio.sleep(0.01)
        if client.websocket.sent:
            break
    mid = client.websocket.sent[0]["headers"]["mid"]
    client.dispatch({"headers": {"mid": mid}, "code": code, "body": body})


async def test_create_chat_returns_cid_via_dispatch():
    client = make_client()
    task = asyncio.create_task(
        _responder(client, {"singleChatConversation": {"cid": "68100583197@goofish"}})
    )
    try:
        cid = await client.create_chat("2207359323701", "1093125158699")
    finally:
        task.cancel()

    assert cid == "68100583197"
    sent = client.websocket.sent[0]
    assert sent["lwp"] == "/r/SingleChatConversation/create"
    assert sent["body"][0]["pairFirst"] == "2207359323701@goofish"


async def test_create_chat_raises_on_error_code():
    client = make_client()
    task = asyncio.create_task(_responder(client, {}, code=400))
    try:
        with pytest.raises(XianyuError):
            await client.create_chat("2207359323701", "1093125158699")
    finally:
        task.cancel()


async def test_send_text_carries_sid():
    client = make_client()
    client.sid = "sid-xyz"
    await client.send_text(client.websocket, "68100583197", "2207359323701", "hi")
    assert client.websocket.sent[0]["headers"]["sid"] == "sid-xyz"


async def test_send_text_safe_marks_transport_result_unknown():
    client = make_client()

    async def fail_send(payload):
        raise OSError("socket closed after write")

    client.websocket.send = fail_send
    with pytest.raises(SendOutcomeUnknown):
        await client.send_text_safe("chat", "buyer", "hello")


@pytest.mark.parametrize("failure", ["network", "non-json"])
async def test_confirm_shipping_marks_ambiguous_response_unknown(failure):
    def handler(request):
        if failure == "network":
            raise httpx.ReadTimeout("request timed out", request=request)
        return httpx.Response(200, text="not json")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = XianyuClient("unb=1; _m_h5_tk=tok_1", http_client=http_client)
    try:
        with pytest.raises(ConfirmOutcomeUnknown):
            await client.confirm_shipping("order-1")
    finally:
        await client.close()


async def test_confirm_shipping_keeps_business_rejection_definite(monkeypatch):
    client = make_client()

    async def fake_mtop(api, data):
        return {"ret": ["FAIL::ORDER_STATUS_ERROR"]}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    assert await client.confirm_shipping("order-1") == (False, "FAIL::ORDER_STATUS_ERROR")


@pytest.mark.parametrize("ret", ["FAIL::NOT_SUCCESS", "SUCCESSFUL"])
async def test_confirm_shipping_does_not_accept_success_substrings(monkeypatch, ret):
    client = make_client()

    async def fake_mtop(api, data):
        return {"ret": [ret]}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    assert await client.confirm_shipping("order-1") == (False, ret)


async def test_confirm_shipping_missing_status_is_unknown(monkeypatch):
    client = make_client()

    async def fake_mtop(api, data):
        return {"data": {}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(ConfirmOutcomeUnknown):
        await client.confirm_shipping("order-1")


async def test_list_pending_orders_fetches_pages_and_deduplicates(monkeypatch):
    client = make_client()
    first = {
        "commonData": {"orderId": "1", "itemId": "item-1", "orderStatus": "待发货"},
        "buyerInfoVO": {"buyerId": "buyer-1", "userNick": "Buyer 1"},
        "priceVO": {"totalPrice": "3.50", "buyNum": 2},
    }
    closed = {"commonData": {"orderId": "closed", "orderStatus": "已发货"}}
    last = {
        "commonData": {"orderId": "2", "itemId": "item-2", "orderStatus": "待发货"},
        "buyerInfoVO": {"buyerId": "buyer-2", "userNick": "Buyer 2"},
        "priceVO": {"totalPrice": "5.00", "buyNum": 1},
    }
    pages = [
        [first, closed],
        [first, last],
        [],
    ]
    requests = []

    async def fake_mtop(api, data):
        requests.append((api, data.copy()))
        return {"ret": ["SUCCESS::调用成功"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders(page_size=2)

    assert [order["order_id"] for order in orders] == ["1", "2"]
    assert orders[0] == {
        "order_id": "1",
        "item_id": "item-1",
        "buyer_id": "buyer-1",
        "buyer_name": "Buyer 1",
        "amount": "3.50",
        "quantity": 2,
        "raw": first,
    }
    assert [data["pageNumber"] for _, data in requests] == [1, 2, 3]
    assert all(data["rowsPerPage"] == 2 for _, data in requests)
    assert all(api == "mtop.taobao.idle.trade.merchant.sold.get" for api, _ in requests)


@pytest.mark.parametrize("failure", ["exception", "ret", "items", "transport", "substring-ret"])
async def test_list_pending_orders_preserves_orders_when_later_page_fails(monkeypatch, failure):
    client = make_client()
    calls = []
    first_item = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        if data["pageNumber"] == 1:
            return {"ret": ["SUCCESS"], "data": {"module": {"items": [first_item]}}}
        if failure == "exception":
            raise XianyuError("page 2 failed")
        if failure == "transport":
            raise OSError("page 2 transport failed")
        if failure == "ret":
            return {"ret": ["FAIL::page 2 failed"], "data": {"module": {"items": []}}}
        if failure == "substring-ret":
            return {
                "ret": ["FAIL::NOT_SUCCESS"],
                "data": {"module": {"items": [{"commonData": {
                    "orderId": "stale", "orderStatus": "待发货",
                }}]}},
            }
        return {"ret": ["SUCCESS"], "data": {"module": {"items": 0}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(OrderScanIncomplete) as exc:
        await client.list_pending_orders()

    assert [order["order_id"] for order in exc.value.orders] == ["1"]
    assert calls == [1, 2]


async def test_list_pending_orders_merges_richer_duplicate(monkeypatch):
    client = make_client()
    incomplete = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}
    complete = {
        "commonData": {"orderId": "1", "itemId": "item-1", "orderStatus": "待发货"},
        "buyerInfoVO": {"buyerId": "buyer-1", "userNick": "Buyer 1"},
        "priceVO": {"totalPrice": "3.50", "buyNum": 2},
    }
    pages = [[incomplete], [complete], []]

    async def fake_mtop(api, data):
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    assert await client.list_pending_orders() == [
        {
            "order_id": "1",
            "item_id": "item-1",
            "buyer_id": "buyer-1",
            "buyer_name": "Buyer 1",
            "amount": "3.50",
            "quantity": 2,
            "raw": complete,
        }
    ]


async def test_list_pending_orders_fetches_beyond_one_hundred_pages(monkeypatch):
    client = make_client()
    calls = []

    async def fake_mtop(api, data):
        page = data["pageNumber"]
        calls.append(page)
        items = [] if page == 106 else [{"commonData": {
            "orderId": str(page), "orderStatus": "待发货",
        }}]
        return {"ret": ["SUCCESS"], "data": {"module": {"items": items}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert len(orders) == 105
    assert calls == list(range(1, 107))


async def test_list_pending_orders_continues_after_overlapping_page(monkeypatch):
    client = make_client()
    first = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}
    second = {"commonData": {"orderId": "2", "orderStatus": "待发货"}}
    third = {"commonData": {"orderId": "3", "orderStatus": "待发货"}}
    pages = [[first, second], [first], [third], []]
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert [order["order_id"] for order in orders] == ["1", "2", "3"]
    assert calls == [1, 2, 3, 4]


async def test_list_pending_orders_continues_after_nonconsecutive_page_signature(monkeypatch):
    client = make_client()
    pending = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}
    other = {"commonData": {"orderId": "2", "orderStatus": "待发货"}}
    shipped = {"commonData": {"orderId": "1", "orderStatus": "已发货"}}
    third = {"commonData": {"orderId": "3", "orderStatus": "待发货"}}
    pages = [[pending], [other], [shipped], [third], []]
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert [order["order_id"] for order in orders] == ["2", "3"]
    assert calls == [1, 2, 3, 4, 5]


async def test_list_pending_orders_caps_record_count_and_page_size(monkeypatch):
    monkeypatch.setattr("app.client._MAX_PENDING_ORDER_RECORDS", 3)
    client = make_client()
    calls = []

    async def fake_mtop(api, data):
        calls.append(data)
        return {"ret": ["SUCCESS"], "data": {"module": {"items": [{
            "commonData": {"orderId": str(data["pageNumber"]), "orderStatus": "待发货"},
        }]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(OrderScanIncomplete) as exc:
        await client.list_pending_orders(page_size=10_000)

    assert [order["order_id"] for order in exc.value.orders] == ["1", "2", "3"]
    assert [request["pageNumber"] for request in calls] == [1, 2, 3, 4]
    assert all(request["rowsPerPage"] == 100 for request in calls)


async def test_list_pending_orders_requests_final_empty_page_after_record_cap(monkeypatch):
    monkeypatch.setattr("app.client._MAX_PENDING_ORDER_RECORDS", 3)
    client = make_client()
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        page_items = {
            1: [
                {"commonData": {"orderId": "1", "orderStatus": "待发货"}},
                {"commonData": {"orderId": "2", "orderStatus": "待发货"}},
            ],
            2: [{"commonData": {"orderId": "3", "orderStatus": "待发货"}}],
        }
        return {"ret": ["SUCCESS"], "data": {"module": {"items": page_items.get(data["pageNumber"], [])}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders(page_size=2)

    assert [order["order_id"] for order in orders] == ["1", "2", "3"]
    assert calls == [1, 2, 3]


async def test_list_pending_orders_stops_when_page_repeats(monkeypatch):
    client = make_client()
    item = {"commonData": {"orderStatus": "已发货"}}
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        return {"ret": ["SUCCESS"], "data": {"module": {"items": [item]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(OrderScanIncomplete) as exc:
        await client.list_pending_orders()
    assert exc.value.orders == []
    assert calls == [1, 2, 3]


async def test_list_pending_orders_reconciles_duplicate_status(monkeypatch):
    client = make_client()
    pending = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}
    shipped = {"commonData": {"orderId": "1", "orderStatus": "已发货"}}
    pages = [[pending], [shipped], []]

    async def fake_mtop(api, data):
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    assert await client.list_pending_orders() == []


async def test_list_pending_orders_does_not_restore_pending_after_shipped_duplicate(monkeypatch):
    client = make_client()
    shipped = {"commonData": {"orderId": "1", "orderStatus": "已发货"}}
    stale_pending = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}
    pages = [[shipped], [stale_pending], []]

    async def fake_mtop(api, data):
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    assert await client.list_pending_orders() == []


async def test_list_pending_orders_normalizes_status_and_merges_raw_fields(monkeypatch):
    client = make_client()
    first = {
        "commonData": {"orderId": "1", "orderStatus": "待发货 "},
        "unrelatedMetadata": "x" * 1000,
    }
    duplicate = {
        "commonData": {"orderId": "1", "orderStatus": "待发货"},
        "itemVO": {"skuId": "sku-1"},
    }
    pages = [[first], [duplicate], []]

    async def fake_mtop(api, data):
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert len(orders) == 1
    assert orders[0]["raw"]["itemVO"]["skuId"] == "sku-1"


async def test_list_pending_orders_continues_after_idless_page(monkeypatch):
    client = make_client()
    pages = [
        [{"commonData": {"orderStatus": "已发货"}}],
        [{"commonData": {"orderId": "later", "orderStatus": "等待卖家发货"}}],
        [],
    ]
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert [order["order_id"] for order in orders] == ["later"]
    assert calls == [1, 2, 3]


async def test_list_pending_orders_continues_after_nonconsecutive_idless_page(monkeypatch):
    client = make_client()
    idless = {"commonData": {"orderStatus": "已发货"}}
    valid = {"commonData": {"orderId": "valid", "orderStatus": "待发货"}}
    ignored = {"commonData": {"orderId": "ignored", "orderStatus": "待发货"}}
    pages = [[idless], [valid], [idless], [ignored], []]
    calls = []

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        return {"ret": ["SUCCESS"], "data": {"module": {"items": pages[data["pageNumber"] - 1]}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    orders = await client.list_pending_orders()

    assert [order["order_id"] for order in orders] == ["valid", "ignored"]
    assert calls == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("response", [
    {"ret": None, "data": {"module": {"items": []}}},
    {"ret": ["SUCCESS"], "data": []},
    {"ret": ["SUCCESS"], "data": False},
    {"ret": ["SUCCESS"], "data": {"module": []}},
    {"ret": ["SUCCESS"], "data": {"module": False}},
    {"ret": ["SUCCESS"], "data": {}},
    {"ret": ["SUCCESS"], "data": {"module": {}}},
    {"ret": ["SUCCESS"]},
])
async def test_list_pending_orders_rejects_malformed_response(monkeypatch, response):
    client = make_client()
    calls = []
    first = {"commonData": {"orderId": "1", "orderStatus": "待发货"}}

    async def fake_mtop(api, data):
        calls.append(data["pageNumber"])
        if data["pageNumber"] == 1:
            return {"ret": ["SUCCESS"], "data": {"module": {"items": [first]}}}
        return response

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(OrderScanIncomplete) as exc:
        await client.list_pending_orders()

    assert [order["order_id"] for order in exc.value.orders] == ["1"]
    assert calls == [1, 2]


@pytest.mark.parametrize("items", [1, "malformed", {"orderId": "1"}, {}, 0, "", False, None])
async def test_list_pending_orders_rejects_non_list_items(monkeypatch, items):
    client = make_client()

    async def fake_mtop(api, data):
        return {"ret": ["SUCCESS"], "data": {"module": {"items": items}}}

    monkeypatch.setattr(client, "mtop", fake_mtop)

    with pytest.raises(OrderScanIncomplete) as exc:
        await client.list_pending_orders()
    assert exc.value.orders == []
