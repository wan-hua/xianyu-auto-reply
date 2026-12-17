"""MiniDaily 专属链接客户端测试（统一接口 /api/open/link）。"""

from __future__ import annotations

import json

import httpx

from app.minidaily import MiniDailyClient, MiniDailyError

KEY = "k" * 43


def _client(handler, api_key: str = KEY) -> MiniDailyClient:
    return MiniDailyClient(
        base_url="http://127.0.0.1:8790",
        api_key=api_key,
        transport=httpx.MockTransport(handler),
    )


async def test_create_invite_uses_open_link():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={
            "ok": True,
            "data": {
                "type": "invite",
                "token": "invite-token",
                "url": "http://127.0.0.1:8790/join?t=invite-token",
                "days": 7,
                "ttl": 1800,
                "expire_text": "11-19 09:08:40",
            },
        })

    invite = await _client(handler).create_invite(7, note="买家#订单")
    assert seen["path"] == "/api/open/link"
    assert seen["key"] == KEY
    assert seen["body"] == {"type": "invite", "days": 7, "note": "买家#订单"}
    assert invite.token == "invite-token"
    assert invite.days == 7
    assert invite.kind == "invite"
    assert invite.ttl == 1800
    assert invite.svg == ""


async def test_create_gift_uses_star():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={
            "ok": True,
            "data": {
                "type": "gift",
                "token": "gift-token",
                "url": "http://127.0.0.1:8790/gift?t=gift-token",
                "star": 2,
                "ttl": 86400,
            },
        })

    gift = await _client(handler).create_gift(2, note="活动")
    assert seen["body"] == {"type": "gift", "star": 2, "note": "活动"}
    assert gift.kind == "gift"
    assert gift.star == 2
    assert gift.ttl == 86400


async def test_invite_rejects_negative_days():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("参数非法时不应发请求")

    try:
        await _client(handler).create_invite(-1)
    except MiniDailyError as exc:
        assert "不能为负数" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_gift_rejects_star_out_of_range():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("参数非法时不应发请求")

    try:
        await _client(handler).create_gift(9)
    except MiniDailyError as exc:
        assert "0~5" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_unauthorized_key_reports_hint():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "error": "缺少 API 密钥"})

    try:
        await _client(handler).create_invite(1)
    except MiniDailyError as exc:
        assert "API 密钥" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_non_json_response_mentions_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="<html>404 Not Found</html>")

    try:
        await _client(handler).create_invite(1)
    except MiniDailyError as exc:
        text = str(exc)
        assert "HTTP 404" in text and "404 Not Found" in text
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_type_mismatch_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "ok": True,
            "data": {"type": "gift", "token": "t", "url": "http://x/y"},
        })

    try:
        await _client(handler).create_invite(1)
    except MiniDailyError as exc:
        assert "类型不符" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_missing_key_fails_fast():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("未配置密钥时不应发请求")

    try:
        await _client(handler, api_key="").create_invite(1)
    except MiniDailyError as exc:
        assert "API 密钥" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")


async def test_api_error_is_passed_through():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "error": "days 不能为负"})

    try:
        await _client(handler).create_invite(1)
    except MiniDailyError as exc:
        assert "days 不能为负" in str(exc)
    else:
        raise AssertionError("应当抛出 MiniDailyError")
