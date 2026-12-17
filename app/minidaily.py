"""MiniDaily 专属链接客户端（mdrd-webui 统一接口 /api/open/link）。

一次请求生成一条链接，type 决定用途：

- invite：账号入池，参数 days（0 = 永久挂载），链接 30 分钟一次性有效
- gift：吧唧赠送，参数 star（0 = 不限星级），链接 24 小时有效

密钥是面板「设置」页生成的 API 密钥，走 X-API-Key 头；不写日志、不拼 URL。
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .config import settings

#: 统一入口；旧的 /api/invites 已不再使用
OPEN_LINK_PATH = "/api/open/link"

KIND_INVITE = "invite"
KIND_GIFT = "gift"
KINDS = (KIND_INVITE, KIND_GIFT)

#: 服务端 TTL 常量，仅用于回包缺 ttl 时兜底展示
DEFAULT_TTL = {KIND_INVITE: 1800, KIND_GIFT: 86400}

KIND_NAMES = {KIND_INVITE: "账号入池", KIND_GIFT: "吧唧赠送"}


class MiniDailyError(RuntimeError):
    """MiniDaily 接口调用失败。"""


@dataclass(slots=True)
class MiniDailyInvite:
    """一条已生成的专属链接。

    kind=invite 时 days 有效；kind=gift 时 star 有效。
    svg 是历史字段：统一接口不返回二维码图形，保留空串避免调用方解包失败。
    """

    token: str
    url: str
    days: int = 0
    expire_text: str = ""
    kind: str = KIND_INVITE
    star: int = 0
    ttl: int = 0
    svg: str = ""


class MiniDailyClient:
    """极简客户端：每次生成链接时复用一次短连接。"""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base = settings.minidaily_api_base if base_url is None else base_url
        self.base_url = (base or "").rstrip("/")
        key = settings.minidaily_api_key if api_key is None else api_key
        self.api_key = (key or "").strip()
        self.transport = transport

    async def create_link(
        self,
        kind: str,
        *,
        days: int | None = None,
        star: int | None = None,
        note: str = "",
    ) -> MiniDailyInvite:
        """调统一入口生成一条链接；参数按 type 校验，不合法直接报错。"""
        if kind not in KINDS:
            raise MiniDailyError("链接类型只能是 invite（账号入池）或 gift（吧唧赠送）")
        if not self.base_url:
            raise MiniDailyError("未配置 MiniDaily 地址（面板「设置 → MiniDaily 专属链接」）")
        if not self.api_key:
            raise MiniDailyError("未配置 MiniDaily API 密钥（面板「设置 → MiniDaily 专属链接」）")

        body: dict[str, object] = {"type": kind}
        if kind == KIND_INVITE:
            try:
                days = int(days if days is not None else 0)
            except (TypeError, ValueError) as exc:
                raise MiniDailyError("账号入池天数必须是整数") from exc
            if days < 0:
                raise MiniDailyError("账号入池天数不能为负数")
            body["days"] = days
        else:
            try:
                star = int(star if star is not None else 0)
            except (TypeError, ValueError) as exc:
                raise MiniDailyError("吧唧星级必须是整数") from exc
            if star < 0 or star > 5:
                raise MiniDailyError("吧唧星级只能是 0~5（0 = 不限）")
            body["star"] = star
        if note:
            body["note"] = note

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=5.0),
                transport=self.transport,
            ) as client:
                resp = await client.post(
                    self.base_url + OPEN_LINK_PATH,
                    headers={"X-API-Key": self.api_key, "Content-Type": "application/json"},
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise MiniDailyError("MiniDaily 网络请求失败：" + str(exc)) from exc

        raw_text = resp.text or ""
        try:
            payload = resp.json()
        except ValueError:
            snippet = " ".join(raw_text.split())[:160]
            raise MiniDailyError(
                "MiniDaily 返回非 JSON（HTTP " + str(resp.status_code) + "）："
                + (snippet or "空响应")
            ) from None
        if resp.status_code == 401:
            raise MiniDailyError(
                "MiniDaily 拒绝请求：API 密钥无效或未生成（面板「设置 → MiniDaily 专属链接」）"
            )
        if resp.status_code != 200 or not payload.get("ok"):
            raise MiniDailyError(
                "MiniDaily 生成" + KIND_NAMES.get(kind, "链接") + "失败："
                + str(payload.get("error") or ("HTTP " + str(resp.status_code)))
            )

        data = payload.get("data") or {}
        token = str(data.get("token") or "").strip()
        url = str(data.get("url") or "").strip()
        if not token or not url:
            raise MiniDailyError("MiniDaily 生成成功但没有返回链接")
        echoed = str(data.get("type") or kind).strip().lower()
        if echoed != kind:
            raise MiniDailyError(
                "MiniDaily 返回的链接类型不符（请求 " + kind + "，返回 " + echoed + "）"
            )
        try:
            result_days = int(data.get("days", days or 0) or 0)
        except (TypeError, ValueError):
            result_days = int(days or 0)
        try:
            result_star = int(data.get("star", star or 0) or 0)
        except (TypeError, ValueError):
            result_star = int(star or 0)
        try:
            ttl = int(data.get("ttl") or DEFAULT_TTL.get(kind, 0))
        except (TypeError, ValueError):
            ttl = DEFAULT_TTL.get(kind, 0)
        return MiniDailyInvite(
            token=token,
            url=url,
            days=result_days,
            expire_text=str(data.get("expire_text") or ""),
            kind=kind,
            star=result_star,
            ttl=ttl,
        )

    async def create_invite(self, days: int, note: str = "") -> MiniDailyInvite:
        """账号入池链接；days=0 表示永久挂载。"""
        return await self.create_link(KIND_INVITE, days=days, note=note)

    async def create_gift(self, star: int = 0, note: str = "") -> MiniDailyInvite:
        """吧唧赠送链接；star=0 表示不限星级。"""
        return await self.create_link(KIND_GIFT, star=star, note=note)
