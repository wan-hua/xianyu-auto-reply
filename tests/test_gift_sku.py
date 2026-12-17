"""同价吧唧规格发货：用替身验证判定、建链参数、消息和持久记录。"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.runner import _pick_gift_tier
from test_upstream import FakeMiniDailyClient, FakeProvisioner, UPSTREAM_RULE, build, paid_frame

TIERS = [
    {"sku_id": f"sku-{star}", "label": str(star), "price": 0.01 if star < 4 else float(star),
     "days": 0, "star": star}
    for star in range(1, 6)
]
ORDER_ID = "2503688126356636370"

def make_order(star=3, *, source="label", quantity=1):
    item = {}
    if source in ("label", "both"):
        item["itemInfoLines"] = [{"key": "规格", "value": str(star)}]
    if source in ("sku", "both"):
        item["skuId"] = f"sku-{star}"
    return {
        "commonData": {"orderId": ORDER_ID, "orderStatus": "待发货"},
        "itemVO": item,
        "priceVO": {"actualPayFee": str(0.01 * quantity), "buyNum": str(quantity)},
    }

async def setup_gift(db, monkeypatch, order):
    fake = FakeMiniDailyClient()
    monkeypatch.setattr("app.runner.MiniDailyClient", lambda: fake)
    await db.save_rule({
        **UPSTREAM_RULE, "mode": "minidaily", "link_type": "gift",
        "duration_mode": "tiers", "price_tiers": TIERS,
        "content": "吧唧：{qr_url} 星级 {star}",
    })
    worker, _ = await build(db, FakeProvisioner(), order=order)
    return worker, fake

@pytest.mark.parametrize("star", [1, 2, 3])
@pytest.mark.parametrize("source", ["label", "sku", "both"])
async def test_equal_price_gift_im_delivers_selected_star(db, monkeypatch, star, source):
    worker, fake = await setup_gift(db, monkeypatch, make_order(star, source=source))
    await worker._on_frame(paid_frame())
    assert [call[0] for call in fake.gifts] == [star]
    assert fake.calls == []
    assert worker.client.confirmed == [ORDER_ID]
    assert f"{star}★" in worker.client.sent[0][2]
    records = await db.list_orders()
    assert records[0]["status"] == "delivered"
    assert f"{star}★" in records[0]["detail"]

@pytest.mark.parametrize("star", [1, 2, 3])
@pytest.mark.parametrize("quantity", [1, 2])
async def test_equal_price_gift_poll_uses_raw_spec_with_amount_hint(db, monkeypatch, star, quantity):
    raw = make_order(star, quantity=quantity)
    worker, fake = await setup_gift(db, monkeypatch, None)
    worker._resolve_chat = AsyncMock(return_value=("gift-chat", ""))
    worker._find_order_cached = AsyncMock(side_effect=AssertionError("poll already has raw order"))
    ok = await worker._fulfil_order({
        "order_id": ORDER_ID, "item_id": "item-1", "buyer_id": "buyer-1",
        "buyer_name": "测试买家", "quantity": quantity,
        "amount_cny_hint": 0.01 * quantity, "raw": raw,
    })
    assert ok is True
    assert [call[0] for call in fake.gifts] == [star] * quantity
    assert worker.client.confirmed == [ORDER_ID]
    records = await db.list_orders()
    assert records[0]["quantity"] == quantity
    assert records[0]["amount_cny"] == pytest.approx(0.01 * quantity)
    assert f"{star}★" in worker.client.sent[0][2]

@pytest.mark.parametrize("bad_spec", [
    {},
    {"itemInfoLines": [{"key": "规格", "value": "13"}]},
    {"skuId": "unknown"},
    {"skuId": "sku-3", "itemInfoLines": [{"key": "规格", "value": "1"}]},
])
async def test_ambiguous_or_conflicting_gift_does_not_create_or_send(db, monkeypatch, bad_spec):
    order = make_order()
    order["itemVO"] = bad_spec
    worker, fake = await setup_gift(db, monkeypatch, order)
    await worker._on_frame(paid_frame())
    assert fake.gifts == []
    assert worker.client.sent == []
    assert worker.client.confirmed == []
    records = await db.list_orders()
    assert records[0]["status"] == "invite_failed"
    assert "无法唯一确定吧唧规格" in records[0]["detail"]

@pytest.mark.parametrize("amount, expected", [(0.01, None), (0.02, None), (4.0, 4), (3.8, 4), (100.0, None)])
def test_gift_price_fallback_requires_unique_candidate(amount, expected):
    result = _pick_gift_tier(TIERS, None, amount)
    assert (result["star"] if result else None) == expected

def test_gift_spec_matching_handles_aliases_and_normalization():
    order = {"item": {"sku_id": "sku-3", "itemInfoLines": {"key": "商品规格", "value": " 3 "}}}
    assert _pick_gift_tier(TIERS, order, 0.01)["star"] == 3

def test_gift_duplicate_specs_and_price_ties_are_rejected():
    duplicated = TIERS + [dict(TIERS[2])]
    assert _pick_gift_tier(duplicated, make_order(source="sku"), 0.01) is None
    assert _pick_gift_tier(duplicated, make_order(), 0.01) is None
    assert _pick_gift_tier([TIERS[3], TIERS[4]], None, 4.5) is None
    order = make_order(source="sku")
    order["commonData"]["skuId"] = "sku-1"
    assert _pick_gift_tier(TIERS, order, 0.01) is None

async def test_wrong_order_response_blocks_gift(db, monkeypatch):
    worker, fake = await setup_gift(db, monkeypatch, None)
    wrong = make_order(source="sku")
    wrong["commonData"]["orderId"] = "another-order"
    worker._find_order_cached = AsyncMock(return_value=wrong)
    worker._resolve_chat = AsyncMock(return_value=("gift-chat", ""))
    ok = await worker._fulfil_order({
        "order_id": ORDER_ID, "item_id": "item-1", "buyer_id": "buyer-1",
        "buyer_name": "测试买家", "quantity": 1, "amount_cny_hint": 0.01,
    })
    assert ok is False
    assert fake.gifts == []
    assert worker.client.confirmed == []
    assert worker.client.sent == []
    assert "订单号不一致" in (await db.list_orders())[0]["detail"]

@pytest.mark.parametrize("source", ["raw", "lookup"])
async def test_missing_order_id_cannot_select_another_orders_sku(db, monkeypatch, source):
    raw = make_order(1, source="sku")
    raw["commonData"].pop("orderId")
    worker, fake = await setup_gift(db, monkeypatch, None)
    worker._find_order_cached = AsyncMock(return_value=raw if source == "lookup" else None)
    worker._resolve_chat = AsyncMock(return_value=("gift-chat", ""))
    ok = await worker._fulfil_order({
        "order_id": ORDER_ID, "item_id": "item-1", "buyer_id": "buyer-1",
        "buyer_name": "测试买家", "quantity": 1, "amount_cny_hint": 0.01,
        "raw": raw if source == "raw" else {},
    })
    assert ok is False
    assert fake.gifts == []
    assert worker.client.sent == []
    assert worker.client.confirmed == []
    assert (await db.list_orders())[0]["status"] == "invite_failed"
