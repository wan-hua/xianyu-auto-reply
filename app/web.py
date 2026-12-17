"""Web 管理后台：FastAPI 路由 + 极简 HTML 面板。"""

from __future__ import annotations

import asyncio
import hmac
import html
import ipaddress
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from .account_pool import parse_accounts
from .autoreply import KINDS, MATCH_TYPES
from .config import (
    K2018Instance,
    apply_saved_k2018_config,
    apply_saved_minidaily_config,
    apply_saved_social_config,
    apply_saved_xxgkami_config,
    k2018_admin_ready,
    k2018_ready,
    minidaily_ready,
    settings,
    social_any_enabled,
    xxgkami_ready,
)
from .db import Database, now_iso
from .memory import rss_mb
from .qrlogin import STATUS_TEXT, LoginError, QrLoginManager, render_qr_png
from .runner import WorkerManager

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_TEMPLATE_HTML: str | None = None
_ACCOUNT_TEMPLATE_HTML: str | None = None


def _safe_filename(value: str, fallback: str = "account") -> str:
    """下载文件名只保留安全字符，避免 uin/订单号里的符号破坏响应头。"""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).strip("._")
    return (cleaned or fallback)[:80]


def _account_page_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
        "Referrer-Policy": "no-referrer",
    }


def _account_error_page(status_code: int, title: str, detail: str) -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex,nofollow\"><title>"
        + html.escape(title)
        + "</title><style>body{margin:0;background:#f5f6f8;color:#1b1f24;"
        "font:15px/1.7 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',sans-serif}"
        "main{max-width:560px;margin:12vh auto;padding:28px;background:#fff;border:1px solid #e5e7eb;"
        "border-radius:14px}h1{font-size:20px;margin:0 0 10px}p{color:#6b7280;margin:0}</style>"
        "</head><body><main><h1>" + html.escape(title) + "</h1><p>" + html.escape(detail)
        + "</p></main></body></html>"
    )
    return HTMLResponse(body, status_code=status_code, headers=_account_page_headers())


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    cookie: str = Field(default="", max_length=16 * 1024)
    remark: str = Field(default="", max_length=200)
    enabled: bool = True


class K2018InstanceIn(BaseModel):
    """面板里维护的一个 2018K 实例。"""

    name: str = Field(min_length=1, max_length=32)
    software_id: str = Field(min_length=32, max_length=32)


class XXGKamiInstanceIn(BaseModel):
    """每个实例独立密钥；留空只能沿用同一 ID 的旧值。"""

    name: str = Field(min_length=1, max_length=32)
    instance_id: str = Field(min_length=1, max_length=64)
    api_key: str = Field(default="", repr=False)


class XXGKamiConfigIn(BaseModel):
    api_base: str = Field(default="", max_length=200)
    instances: list[XXGKamiInstanceIn] = Field(default_factory=list, max_length=20)


class SocialConfigIn(BaseModel):
    """订单自动化开关与评价内容。"""

    auto_flower: bool = False
    auto_remind_receipt: bool = False
    auto_rate: bool = False
    auto_receive_flower: bool = True
    rate_content: str = Field(default="", max_length=500)


class MinidailyConfigIn(BaseModel):
    """面板保存的 MiniDaily 专属链接接入配置；地址或密钥留空表示保持原值。"""

    api_base: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=200)
    clear_key: bool = False


class K2018ConfigIn(BaseModel):
    """面板保存的 2018K 接入配置；密码/OpenId 留空表示保持原值。"""

    openid: str = Field(default="", max_length=64)
    instances: list[K2018InstanceIn] = Field(default_factory=list, max_length=20)
    admin_username: str = Field(default="", max_length=128)
    admin_password: str = Field(default="", max_length=256)
    clear_admin: bool = False


class PriceTierIn(BaseModel):
    """多规格商品的一档：规格名 + 价格 + 卡密天数 / 账号数。"""

    sku_id: str = Field(default="", max_length=64)
    label: str = Field(default="", max_length=64)
    price: float = Field(ge=0, le=1_000_000)
    #: 0 = 永久卡（2018K 约定 day/hour/minute 全为 0）
    days: int = Field(ge=0, le=36500)
    #: 账号池模式：这一档每件发多少个账号；0 = 未配置，回退按订单件数
    accounts: int = Field(default=0, ge=0, le=10_000)
    #: MiniDaily 吧唧赠送模式：这一档赠送的星级（0 = 不限）
    star: int = Field(default=0, ge=0, le=5)


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    item_id: str = Field(default="*", max_length=64)
    enabled: bool = True
    mode: str = Field(default="text", pattern="^(text|card|upstream|xxgkami|minidaily|accounts)$")
    content: str = Field(default="", max_length=5000)
    auto_confirm: bool = False
    priority: int = 0
    remark: str = Field(default="", max_length=200)
    #: 2018K 模式：规则绑定哪个实例、卡密多少天
    software_id: str = Field(default="", max_length=64)
    #: fixed = 本商品固定天数；per_amount = 订单金额 × 每元天数；tiers = 规格档位
    duration_mode: str = Field(default="fixed", pattern="^(fixed|per_amount|tiers)$")
    fixed_days: int = Field(default=1, ge=0, le=36500)
    days_per_cny: float = Field(default=1.0, gt=0, le=3650)
    #: 多规格商品：天卡/周卡/月卡各自的价格与天数；账号池模式用 accounts 表示每档账号数
    price_tiers: list[PriceTierIn] = Field(default_factory=list)
    #: MiniDaily 专属链接：invite = 账号入池（天数走 duration_mode）/ gift = 吧唧赠送（用 star）
    link_type: str = Field(default="invite", pattern="^(invite|gift)$")
    #: gift 时的吧唧星级：0 = 不限，1~5 = 仅该星级
    star: int = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def validate_xxgkami(self) -> RuleIn:
        if self.mode == "xxgkami":
            if not re.fullmatch(r"[A-Za-z0-9]{16}", self.software_id):
                raise ValueError("小小怪实例 ID 必须是 16 位字母数字，区分大小写")
            if self.fixed_days > 365 or any(tier.days > 365 for tier in self.price_tiers):
                raise ValueError("小小怪时长仅支持 0（永久）或 1~365 天")
            if self.duration_mode == "per_amount" and self.days_per_cny > 365:
                raise ValueError("小小怪每元天数不能超过 365；最终订单时长也不能超过 365 天")
        return self


class ReplyRuleIn(BaseModel):
    """一条自动回复规则。kind=item 是商品自动回复，kind=keyword 是关键词自动回复。"""

    name: str = Field(min_length=1, max_length=64)
    kind: str = Field(default="keyword", pattern="^(" + "|".join(KINDS) + ")$")
    item_id: str = Field(default="*", max_length=64)
    #: 关键词（逗号 / 分号 / 竖线 / 换行分隔），kind=keyword 时必填
    keywords: str = Field(default="", max_length=1000)
    #: contains 包含 / exact 完全一致 / regex 正则
    match_type: str = Field(default="contains", pattern="^(" + "|".join(MATCH_TYPES) + ")$")
    content: str = Field(default="", max_length=5000)
    enabled: bool = True
    #: 同一个会话只回一次（否则买家每发一句都会被回一遍）
    once_per_chat: bool = True
    #: 同一买家多少秒内不再回同一条规则；0 = 不限制
    cooldown: int = 60
    priority: int = 0
    remark: str = Field(default="", max_length=200)


class LoginIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    remark: str = Field(default="", max_length=200)


class CardsIn(BaseModel):
    item_id: str = Field(default="*", max_length=64)
    contents: list[Annotated[str, Field(max_length=2000)]] = Field(default_factory=list)
    raw_text: str = Field(default="", max_length=1_000_000)


class AccountPoolIn(BaseModel):
    """账号池导入：raw_text 可以是 JSON 数组、JSONL 或逐行文本。"""

    item_id: str = Field(default="*", max_length=64)
    filename: str = Field(default="", max_length=200)
    raw_text: str = Field(min_length=1, max_length=10_000_000)


def k2018_view() -> dict[str, Any]:
    """2018K 对外展示状态：只给实例名/ID 后 8 位，不回显 OpenId 和密码。"""
    return {
        "ready": k2018_ready(),
        "api_base": settings.k2018_api_base,
        "openid_set": bool(settings.k2018_openid),
        "admin_ready": k2018_admin_ready(),
        "instances": [
            {"name": item.name, "software_id": item.software_id, "tail": item.tail}
            for item in settings.k2018_instances
        ],
    }


def xxgkami_view() -> dict[str, Any]:
    """只展示非敏感实例信息，不包含密钥。"""
    return {
        "ready": xxgkami_ready(),
        "api_base": settings.xxgkami_api_base,
        "instances": [
            {
                "name": item.name,
                "instance_id": item.instance_id,
                "software_id": item.instance_id,
                "tail": item.tail,
                "api_key_set": bool(item.api_key),
            }
            for item in settings.xxgkami_instances
        ],
    }


def social_view() -> dict[str, Any]:
    """订单自动化开关（不包含任何凭据）。"""
    return {
        "auto_flower": bool(settings.social_auto_flower),
        "auto_remind_receipt": bool(settings.social_auto_remind),
        "auto_rate": bool(settings.social_auto_rate),
        "auto_receive_flower": bool(settings.social_auto_receive_flower),
        "rate_content": settings.social_rate_content,
        "since": settings.social_since,
    }


def minidaily_view() -> dict[str, Any]:
    """MiniDaily 专属链接接入状态；只回显地址与是否已配密钥，不回显密钥本身。"""
    return {
        "ready": minidaily_ready(),
        "api_base": settings.minidaily_api_base,
        "api_key_set": bool(settings.minidaily_api_key),
    }


class _RateLimiter:
    """进程内固定窗口限流；单进程部署够用，重启清零。"""

    def __init__(self, limit: int, window: float, *, max_keys: int = 2048) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._hits: dict[str, tuple[float, int]] = {}

    def blocked_for(self, key: str) -> float:
        entry = self._hits.get(key)
        if entry is None:
            return 0.0
        started, count = entry
        elapsed = time.monotonic() - started
        if elapsed >= self.window:
            self._hits.pop(key, None)
            return 0.0
        return (self.window - elapsed) if count >= self.limit else 0.0

    def hit(self, key: str) -> None:
        now = time.monotonic()
        if len(self._hits) > self.max_keys:
            self._hits.clear()
        started, count = self._hits.get(key, (now, 0))
        if now - started >= self.window:
            started, count = now, 0
        self._hits[key] = (started, count + 1)

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


class _BodyLimitMiddleware:
    """ASGI 层请求体上限；在 FastAPI 读 body / 鉴权依赖之前生效。"""

    def __init__(self, app: Any, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max(1, max_bytes)

    @property
    def _detail(self) -> str:
        return f"请求体太大（上限 {self.max_bytes // 1024 // 1024} MB）"

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                length = int(raw_length)
            except ValueError:
                await self._reject(scope, receive, send, 400, "Content-Length 无效")
                return
            if length < 0 or length > self.max_bytes:
                await self._reject(scope, receive, send, 413, self._detail)
                return

        received = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(status_code=413, detail=self._detail)
            return message

        await self.app(scope, limited_receive, send)

    @staticmethod
    async def _reject(
        scope: dict[str, Any], receive: Any, send: Any, status: int, detail: str
    ) -> None:
        response = JSONResponse({"detail": detail}, status_code=status)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        await response(scope, receive, send)


def create_app(db: Database | None = None, manager: WorkerManager | None = None) -> FastAPI:
    database = db or Database(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.init()
        # 面板保存过就以数据库为准；没有保存过则继续用 .env 的初始值
        try:
            saved = await database.get_all_config()
            apply_saved_k2018_config({k: v for k, v in saved.items() if k.startswith("k2018_")})
            apply_saved_xxgkami_config(saved)
            apply_saved_social_config({k: v for k, v in saved.items() if k.startswith("social_")})
            apply_saved_minidaily_config(
                {k: v for k, v in saved.items() if k.startswith("minidaily_")}
            )
        except Exception as exc:  # pragma: no cover - 数据库异常时不阻塞启动
            logger.warning("读取 2018K 面板配置失败：%s", exc)
        mgr = manager or WorkerManager(database)
        app.state.manager = mgr
        logger.info("进程内存基线：%.0f MB", rss_mb())
        await mgr.sync()

        async def _memory_watch() -> None:
            while True:
                await asyncio.sleep(300)
                usage = rss_mb()
                if settings.memory_warn_mb and usage >= settings.memory_warn_mb:
                    logger.warning(
                        "进程内存 %.0f MB，已超过警戒线 %s MB；请检查账号数或消息保留期",
                        usage, settings.memory_warn_mb,
                    )

        async def _prune_messages() -> None:
            while True:
                await asyncio.sleep(3600)
                days = settings.message_retention_days
                if days > 0:
                    try:
                        deleted = await database.prune_history(days)
                        if deleted:
                            logger.info("清理消息流水：删除 %s 条（保留 %s 天）", deleted, days)
                    except Exception as exc:
                        logger.warning("清理消息流水失败：%s", exc)

        async def _purge_account_links() -> None:
            """每小时清理过期账号链接；启动时也先扫一遍，避免过期数据跨重启残留。"""
            while True:
                try:
                    deleted = await database.purge_expired_account_links()
                    if deleted["links"] or deleted["accounts"]:
                        logger.info(
                            "清理过期账号链接：%s 条链接、%s 个账号",
                            deleted["links"], deleted["accounts"],
                        )
                except Exception as exc:
                    logger.warning("清理过期账号链接失败：%s", exc)
                await asyncio.sleep(3600)

        memory_task = asyncio.create_task(_memory_watch(), name="memory-watch")
        prune_task = asyncio.create_task(_prune_messages(), name="message-prune")
        account_purge_task = asyncio.create_task(_purge_account_links(), name="account-link-purge")
        try:
            yield
        finally:
            memory_task.cancel()
            prune_task.cancel()
            account_purge_task.cancel()
            await mgr.stop_all()
            await app.state.qr.close()

    app = FastAPI(
        title="闲鱼自动发货工具", version="0.1.0", lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.add_middleware(
        _BodyLimitMiddleware,
        max_bytes=max(1, settings.max_body_mb) * 1024 * 1024,
    )
    app.state.db = database
    app.state.qr = QrLoginManager()

    _ALLOWED_HOSTS = frozenset(
        {"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0", "[::]"}  # noqa: S104
        | {part.strip().lower() for part in settings.allowed_hosts.split(",") if part.strip()}
        | {settings.host.lower()}
    )

    def _host_ok(request: Request) -> bool:
        raw = (request.headers.get("host") or "").strip().lower()
        if not raw:
            return True
        if raw.startswith("["):
            host = raw.split("]")[0] + "]"
        elif ":" in raw:
            host = raw.split(":")[0]
        else:
            host = raw
        return host in _ALLOWED_HOSTS or _is_ip_literal(host)

    @app.middleware("http")
    async def _guard_requests(request: Request, call_next):
        """Host / 跨站 / 安全响应头；挡 DNS rebinding 与 CSRF。"""
        if not _host_ok(request):
            logger.warning("拒绝可疑 Host 的请求：%s %s", request.method, request.headers.get("host"))
            return JSONResponse(
                status_code=400,
                content={"detail": "Host 不在允许列表里。用域名访问请在 XY_ALLOWED_HOSTS 中配置"},
            )
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            logger.warning("拒绝跨站写请求：%s %s", request.method, request.url.path)
            return JSONResponse(status_code=403, content={"detail": "跨站请求被拒绝"})

        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    #: session_id -> 用户填的账号名/备注，扫码成功后用来建账号
    _pending: dict[str, LoginIn] = {}

    def _qr(request: Request) -> QrLoginManager:
        return request.app.state.qr

    def _host_name(raw: str) -> str:
        raw = (raw or "").strip().lower()
        if raw.startswith("["):
            return raw.split("]")[0] + "]"
        if ":" in raw:
            return raw.split(":")[0]
        return raw

    def _is_loopback_host(host: str) -> bool:
        name = (host or "").strip().lower()
        if name in ("localhost", "127.0.0.1", "::1", "[::1]"):
            return True
        try:
            return ipaddress.ip_address(name.strip("[]")).is_loopback
        except ValueError:
            return False

    def _is_loopback(request: Request) -> bool:
        # 同机反代会把 peer 变成 127.0.0.1；带任何代理头都不能当本机。
        proxy_headers = ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-proto")
        if any(request.headers.get(name) for name in proxy_headers):
            return False
        # 即使反代剥掉代理头，只要 Host 是公网域名，也不能走无口令兜底。
        if not _is_loopback_host(_host_name(request.headers.get("host") or "")):
            return False
        return _is_loopback_host((request.client.host if request.client else "") or "")

    def _client_ip(request: Request) -> str:
        return (request.client.host if request.client else "") or "-"

    # 面板一次刷新会并发 9 个接口；阈值不能低到让一次未带 token 的刷新
    # 就把自己锁死，同时仍要限制口令爆破。
    auth_failures = _RateLimiter(limit=30, window=60.0)
    outbound_calls = _RateLimiter(limit=10, window=60.0)

    def _throttle_outbound(request: Request, what: str) -> None:
        _require_same_origin(request)
        key = f"{what}:{_client_ip(request)}"
        wait = outbound_calls.blocked_for(key)
        if wait > 0:
            raise HTTPException(
                status_code=429,
                detail=f"{what} 调用太频繁，请 {int(wait) + 1} 秒后再试",
                headers={"Retry-After": str(int(wait) + 1)},
            )
        outbound_calls.hit(key)

    def _url_host(value: str) -> str:
        try:
            return urlsplit(value).netloc.lower()
        except ValueError:
            return ""

    def _same_origin(request: Request) -> bool:
        site = request.headers.get("sec-fetch-site", "").lower()
        if site == "cross-site":
            return False
        expected_host = (request.headers.get("host") or "").lower()
        origin = request.headers.get("origin") or ""
        if origin:
            return _url_host(origin) == expected_host
        referer = request.headers.get("referer") or ""
        if referer:
            return _url_host(referer) == expected_host
        return site in ("", "same-origin")

    def _require_same_origin(request: Request) -> None:
        if not _same_origin(request):
            logger.warning("拒绝跨站请求：%s %s", request.method, request.url.path)
            raise HTTPException(status_code=403, detail="跨站请求被拒绝")

    async def require_admin(
        request: Request,
        x_admin_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        """管理接口的鉴权。

        行为：
          * 配了 XY_ADMIN_TOKEN → 必须带对的口令（X-Admin-Token 头，
            或 Authorization: Bearer <口令>），错误次数有限流。
          * 没配口令 → **只**放行本机来源，非本机一律 401。
            XY_ADMIN_ALLOW_REMOTE 在这里不生效：它只放宽来源、不校验口令；
            两者都不配就等于把后台交给任何人，这种组合不能放行。

        为什么默认要拦：这些接口能改账号 Cookie、读买家昵称、导出卡密、
        删规则。以前「没配口令 = 谁都能调」，只要放到反代后面就是一扇敞开的门。
        """
        token = x_admin_token or ""
        if not token and authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()

        expected = settings.admin_token
        if expected:
            # 先验证正确口令：限流只针对失败尝试，不能让已经被限流的 IP
            # 连正确口令也进不来（否则面板只能等 60 秒）。
            if hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
                auth_failures.reset(f"auth:{_client_ip(request)}")
                return
            fail_key = f"auth:{_client_ip(request)}"
            wait = auth_failures.blocked_for(fail_key)
            if wait > 0:
                raise HTTPException(
                    status_code=429,
                    detail=f"口令错误次数过多，请 {int(wait) + 1} 秒后再试",
                    headers={"Retry-After": str(int(wait) + 1)},
                )
            auth_failures.hit(fail_key)
            logger.warning("管理口令错误（来源 %s）", _client_ip(request))
            raise HTTPException(status_code=401, detail="管理口令错误")

        if _is_loopback(request):
            return
        raise HTTPException(
            status_code=401,
            detail="未配置 XY_ADMIN_TOKEN，管理接口只允许本机访问"
                   "（XY_ADMIN_ALLOW_REMOTE 只放宽来源、不校验口令，没口令时不会生效）；"
                   "请在 .env 里设置 XY_ADMIN_TOKEN 后再远程使用",
        )

    guard = [Depends(require_admin)]

    def mgr(request: Request) -> WorkerManager:
        return request.app.state.manager

    # -------------------------------------------------------------- 页面

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        global _TEMPLATE_HTML
        if _TEMPLATE_HTML is None:
            _TEMPLATE_HTML = (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(_TEMPLATE_HTML)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # -------------------------------------------------------------- 买家账号链接
    # 这些路由不挂管理口令：买家只拿到不可猜的 token。仍然经过 Host 白名单和
    # 同源/安全头中间件；响应自己带 no-store / noindex，避免被缓存或索引。

    async def _public_account_link(token: str) -> tuple[dict[str, Any] | None, int]:
        if not token or len(token) > 200:
            return None, 404
        link = await database.get_account_link(token)
        if link is None:
            return None, 404
        if link["expired"]:
            # 过期后立即清掉，不等后台每小时任务
            try:
                await database.purge_expired_account_links()
            except Exception as exc:  # pragma: no cover - 清理失败不影响 410
                logger.warning("清理过期账号链接失败：%s", exc)
            return None, 410
        await database.touch_account_link(token)
        return link, 200

    def _render_account_page(link: dict[str, Any], token: str) -> HTMLResponse:
        global _ACCOUNT_TEMPLATE_HTML
        if _ACCOUNT_TEMPLATE_HTML is None:
            _ACCOUNT_TEMPLATE_HTML = (TEMPLATE_DIR / "account.html").read_text(encoding="utf-8")
        accounts = list(link.get("accounts") or [])
        payload = {
            "accounts": accounts,
            "count": len(accounts),
            "expires_at": link.get("expires_at", ""),
            "order_id": link.get("order_id", ""),
        }
        # </script> 必须转义，否则账号字段里的文本可以提前闭合脚本标签
        data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
        page = _ACCOUNT_TEMPLATE_HTML.replace("__DATA__", data).replace("__TOKEN__", token)
        return HTMLResponse(page, headers=_account_page_headers())

    @app.get("/a/{token}", response_class=HTMLResponse)
    async def account_link_page(token: str) -> HTMLResponse:
        link, status = await _public_account_link(token)
        if link is None:
            if status == 410:
                return _account_error_page(410, "链接已过期", "账号信息已按约定删除，请联系卖家重新发货。")
            return _account_error_page(404, "链接不存在", "请检查链接是否完整，或联系卖家重新发货。")
        return _render_account_page(link, token)

    @app.get("/a/{token}/data", dependencies=[])
    async def account_link_data(token: str) -> JSONResponse:
        link, status = await _public_account_link(token)
        if link is None:
            detail = "链接已过期" if status == 410 else "链接不存在"
            return JSONResponse({"detail": detail}, status_code=status, headers=_account_page_headers())
        return JSONResponse(
            {
                "order_id": link.get("order_id", ""),
                "expires_at": link.get("expires_at", ""),
                "count": len(link.get("accounts") or []),
                "accounts": link.get("accounts") or [],
            },
            headers=_account_page_headers(),
        )

    @app.get("/a/{token}/download")
    async def account_link_download(token: str, index: int = 0) -> Response:
        link, status = await _public_account_link(token)
        if link is None:
            detail = "链接已过期" if status == 410 else "链接不存在"
            return JSONResponse({"detail": detail}, status_code=status, headers=_account_page_headers())
        accounts = list(link.get("accounts") or [])
        if index < 0 or index >= len(accounts):
            return JSONResponse({"detail": "账号序号超出范围"}, status_code=400, headers=_account_page_headers())
        account = accounts[index]
        filename = "account-" + _safe_filename(str(account.get("uin") or "unknown")) + ".json"
        return Response(
            content=json.dumps(account, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={
                **_account_page_headers(),
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    @app.get("/a/{token}/download/all")
    async def account_link_download_all(token: str) -> Response:
        link, status = await _public_account_link(token)
        if link is None:
            detail = "链接已过期" if status == 410 else "链接不存在"
            return JSONResponse({"detail": detail}, status_code=status, headers=_account_page_headers())
        accounts = list(link.get("accounts") or [])
        lines = "\n".join(json.dumps(item, ensure_ascii=False) for item in accounts)
        if lines:
            lines += "\n"
        filename = "accounts-" + _safe_filename(str(link.get("order_id") or "order")) + ".jsonl"
        return Response(
            content=lines,
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                **_account_page_headers(),
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    # -------------------------------------------------------------- 账号

    @app.get("/api/accounts", dependencies=guard)
    async def list_accounts() -> list[dict[str, Any]]:
        accounts = await database.list_accounts()
        for account in accounts:
            account["cookie"] = "***" if account["cookie"] else ""
        return accounts

    @app.post("/api/accounts", dependencies=guard)
    async def save_account(payload: AccountIn, request: Request) -> dict[str, Any]:
        from .sign import sanitize_cookie_string

        raw_cookie = payload.cookie.strip()
        cookie = "" if not raw_cookie or raw_cookie == "***" else sanitize_cookie_string(raw_cookie)
        if raw_cookie and raw_cookie != "***" and not cookie:
            raise HTTPException(status_code=400, detail="Cookie 格式无效：至少需要 name=value")
        if not cookie or raw_cookie == "***":
            # 只改备注/开关时前端拿不到原 Cookie，沿用数据库里的旧值
            existing = await database.fetch_one(
                "SELECT cookie FROM accounts WHERE name = ?", (payload.name,)
            )
            cookie = (existing or {}).get("cookie", "")
        account_id = await database.upsert_account(
            payload.name, cookie, payload.remark, payload.enabled
        )
        await mgr(request).sync()
        return {"id": account_id}

    @app.delete("/api/accounts/{account_id}", dependencies=guard)
    async def delete_account(account_id: int, request: Request) -> dict[str, bool]:
        await database.delete_account(account_id)
        await mgr(request).sync()
        return {"ok": True}

    @app.post("/api/accounts/{account_id}/toggle", dependencies=guard)
    async def toggle_account(account_id: int, request: Request, enabled: bool = True) -> dict[str, bool]:
        account = await database.get_account(account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="账号不存在")
        await database.upsert_account(
            account["name"], account["cookie"], account["remark"], enabled
        )
        await mgr(request).sync()
        return {"ok": True}

    # ---------------------------------------------------------- 扫码登录

    @app.post("/api/login/start", dependencies=guard)
    async def login_start(payload: LoginIn, request: Request) -> dict[str, Any]:
        """生成一个闲鱼登录二维码，返回会话 id。"""
        _throttle_outbound(request, "生成二维码")
        qr = _qr(request)
        session_id = uuid.uuid4().hex
        try:
            session = await qr.start(session_id)
        except LoginError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        # 把账号名先记在会话上，扫码成功后直接建账号
        _pending[session_id] = payload
        return {
            "session_id": session_id,
            "qr_url": session.qr_url,
            "status": session.status,
            "status_text": STATUS_TEXT.get(session.status, session.status),
        }

    @app.get("/api/login/{session_id}/qrcode")
    async def login_qrcode(session_id: str, request: Request, _: None = Depends(require_admin)) -> Response:
        """二维码图片（PNG），前端直接 <img src> 显示。"""
        session = _qr(request).get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="二维码会话不存在或已过期")
        return Response(content=render_qr_png(session.qr_url), media_type="image/png")

    @app.get("/api/login/{session_id}/poll", dependencies=guard)
    async def login_poll(session_id: str, request: Request) -> dict[str, Any]:
        """轮询扫码状态；确认后自动把账号存进数据库并开始监听。"""
        _require_same_origin(request)
        qr = _qr(request)
        session = qr.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="二维码会话不存在或已过期")

        try:
            session = await qr.poll(session_id)
        except LoginError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        result: dict[str, Any] = {
            "status": session.status,
            "status_text": STATUS_TEXT.get(session.status, session.status),
            "error": session.error,
        }

        if session.status in ("EXPIRED", "CANCELED", "ERROR"):
            # 不清理的话，每扫一次失败就往内存里留一条永远不走的记录
            _pending.pop(session_id, None)

        if session.status == "CONFIRMED" and session.cookie and not session.error:
            from .sign import sanitize_cookie_string

            cookie = sanitize_cookie_string(session.cookie)
            if not cookie:
                raise HTTPException(status_code=502, detail="扫码返回的 Cookie 格式无效")
            pending = _pending.pop(session_id, None)
            name = pending.name if pending else (session.nick or "闲鱼账号")
            remark = pending.remark if pending else ""
            account_id = await database.upsert_account(name, cookie, remark, True)
            await qr.cancel(session_id)
            await mgr(request).sync()
            result.update({"account_id": account_id, "nick": session.nick, "unb": session.unb})
            logger.info("扫码登录成功，账号 %s 已保存（id=%s）", name, account_id)

        return result

    # -------------------------------------------------------------- 规则

    @app.get("/api/rules", dependencies=guard)
    async def list_rules() -> list[dict[str, Any]]:
        return await database.list_rules()

    @app.post("/api/rules", dependencies=guard)
    async def create_rule(payload: RuleIn) -> dict[str, Any]:
        rule_id = await database.save_rule(payload.model_dump())
        return {"id": rule_id}

    @app.put("/api/rules/{rule_id}", dependencies=guard)
    async def update_rule(rule_id: int, payload: RuleIn) -> dict[str, Any]:
        if await database.get_rule(rule_id) is None:
            raise HTTPException(status_code=404, detail="规则不存在")
        await database.save_rule(payload.model_dump(), rule_id)
        return {"id": rule_id}

    @app.delete("/api/rules/{rule_id}", dependencies=guard)
    async def delete_rule(rule_id: int) -> dict[str, bool]:
        await database.delete_rule(rule_id)
        return {"ok": True}

    # ---------------------------------------------------------- 自动回复

    @app.get("/api/reply-rules", dependencies=guard)
    async def list_reply_rules() -> list[dict[str, Any]]:
        return await database.list_reply_rules()

    def _check_reply_payload(payload: ReplyRuleIn) -> dict[str, Any]:
        data = payload.model_dump()
        if payload.kind == "keyword" and not payload.keywords.strip():
            raise HTTPException(status_code=400, detail="关键词自动回复必须填关键词")
        if not payload.content.strip():
            raise HTTPException(status_code=400, detail="回复内容不能为空，否则买家会收到空消息")
        return data

    @app.post("/api/reply-rules", dependencies=guard)
    async def create_reply_rule(payload: ReplyRuleIn) -> dict[str, Any]:
        rule_id = await database.save_reply_rule(_check_reply_payload(payload))
        return {"id": rule_id}

    @app.put("/api/reply-rules/{rule_id}", dependencies=guard)
    async def update_reply_rule(rule_id: int, payload: ReplyRuleIn) -> dict[str, Any]:
        if await database.get_reply_rule(rule_id) is None:
            raise HTTPException(status_code=404, detail="自动回复规则不存在")
        await database.save_reply_rule(_check_reply_payload(payload), rule_id)
        # 改完规则想立刻重新生效：顺手清掉这条规则的回复记录
        await database.clear_reply_hits(rule_id)
        return {"id": rule_id}

    @app.delete("/api/reply-rules/{rule_id}", dependencies=guard)
    async def delete_reply_rule(rule_id: int) -> dict[str, bool]:
        await database.delete_reply_rule(rule_id)
        await database.clear_reply_hits(rule_id)
        return {"ok": True}

    @app.post("/api/reply-rules/{rule_id}/toggle", dependencies=guard)
    async def toggle_reply_rule(rule_id: int, enabled: bool = True) -> dict[str, bool]:
        """开关一条规则。和「编辑」分开，改开关不清回复记录。"""
        rule = await database.get_reply_rule(rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="自动回复规则不存在")
        rule["enabled"] = enabled
        await database.save_reply_rule(rule, rule_id)
        return {"ok": True}

    @app.post("/api/reply-rules/{rule_id}/reset", dependencies=guard)
    async def reset_reply_rule(rule_id: int) -> dict[str, bool]:
        """清掉这条规则的回复记录，让「同一会话只回一次」重新生效。"""
        if await database.get_reply_rule(rule_id) is None:
            raise HTTPException(status_code=404, detail="自动回复规则不存在")
        await database.clear_reply_hits(rule_id)
        return {"ok": True}

    @app.get("/api/accounts/{account_id}/items", dependencies=guard)
    async def list_account_items(account_id: int, request: Request) -> list[dict[str, Any]]:
        """拉这个账号「在售」的商品，方便在规则里选商品 ID 而不是手抄。"""
        _throttle_outbound(request, "拉商品列表")
        account = await database.get_account(account_id)
        if account is None or not account["cookie"]:
            raise HTTPException(status_code=404, detail="账号不存在或没有 Cookie")

        from .client import CookieExpired, XianyuClient, XianyuError

        try:
            client = XianyuClient(account["cookie"])
        except XianyuError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return await client.list_items()
        except CookieExpired as exc:
            raise HTTPException(status_code=400, detail="Cookie 已失效，请重新扫码登录") from exc
        finally:
            await client.close()

    @app.get("/api/accounts/{account_id}/items/{item_id}/skus", dependencies=guard)
    async def item_skus(account_id: int, item_id: str) -> dict[str, Any]:
        """拉一个商品的规格（天卡/周卡/月卡）与各自价格。

        列表接口只给最低价，多规格必须走商品详情；价格在详情里是「分」，
        client.item_detail 已经换算成元。
        """
        account = await database.get_account(account_id)
        if account is None or not account["cookie"]:
            raise HTTPException(status_code=404, detail="账号不存在或没有 Cookie")

        from .client import CookieExpired, XianyuClient, XianyuError

        try:
            client = XianyuClient(account["cookie"])
        except XianyuError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return await client.item_detail(item_id)
        except CookieExpired as exc:
            raise HTTPException(status_code=400, detail="Cookie 已失效，请重新扫码登录") from exc
        except XianyuError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await client.close()

    # -------------------------------------------------------------- 卡密

    @app.get("/api/cards", dependencies=guard)
    async def list_cards(status: str | None = None) -> list[dict[str, Any]]:
        return await database.list_cards(status)

    @app.get("/api/cards/stock", dependencies=guard)
    async def card_stock() -> list[dict[str, Any]]:
        return await database.card_stock()

    @app.post("/api/cards", dependencies=guard)
    async def add_cards(payload: CardsIn) -> dict[str, Any]:
        contents = list(payload.contents)
        if payload.raw_text.strip():
            contents.extend(line for line in payload.raw_text.splitlines() if line.strip())
        if not contents:
            raise HTTPException(status_code=400, detail="没有可导入的卡密")
        added = await database.add_cards(contents, payload.item_id)
        return {"added": added}

    @app.delete("/api/cards/{card_id}", dependencies=guard)
    async def delete_card(card_id: int) -> dict[str, bool]:
        await database.delete_card(card_id)
        return {"ok": True}

    # -------------------------------------------------------------- 账号池

    @app.get("/api/account-pool", dependencies=guard)
    async def account_pool(status: str | None = None) -> dict[str, Any]:
        accounts = await database.list_account_pool(status, limit=500)
        return {
            "accounts": accounts,
            "stock": await database.account_pool_stock(),
            "links": await database.list_account_links(20),
            "base": settings.account_link_base.rstrip("/"),
            "ttl_days": settings.account_link_ttl_days,
        }

    @app.post("/api/account-pool", dependencies=guard)
    async def import_account_pool(payload: AccountPoolIn) -> dict[str, Any]:
        parsed = parse_accounts(payload.raw_text, payload.filename)
        if not parsed.ok:
            detail = "；".join(parsed.errors[:5]) or "没有解析到可用账号（至少需要 uin 和 password）"
            raise HTTPException(status_code=400, detail=detail)
        added, skipped = await database.add_accounts(parsed.accounts, payload.item_id)
        return {
            "added": added,
            "skipped": skipped,
            "parsed": len(parsed.accounts),
            "errors": parsed.errors[:20],
        }

    @app.delete("/api/account-pool/{account_id}", dependencies=guard)
    async def delete_account_pool(account_id: int) -> dict[str, bool]:
        return {"ok": await database.delete_available_account(account_id)}

    # -------------------------------------------------------------- 记录

    @app.get("/api/orders", dependencies=guard)
    async def list_orders(limit: int = 100) -> list[dict[str, Any]]:
        return await database.list_orders(limit)

    @app.get("/api/messages", dependencies=guard)
    async def list_messages(limit: int = 100) -> list[dict[str, Any]]:
        return await database.list_messages(limit)

    @app.delete("/api/messages", dependencies=guard)
    async def clear_messages() -> dict[str, int]:
        """清空消息流水；只删 messages，不影响订单、规则和卡密。"""
        return {"deleted": await database.clear_messages()}

    # -------------------------------------------------------------- 设置

    @app.get("/api/config", dependencies=guard)
    async def show_config(request: Request) -> dict[str, Any]:
        """前端展示用的运行状态；只暴露实例名称/ID 后 8 位，不回显 OpenId 和后台密码。"""
        k2018 = k2018_view()
        health = getattr(mgr(request), "k2018_health", None)
        if health is not None:
            k2018["health"] = health()
        else:
            k2018["health"] = {"ok": None, "error": "", "checked_at": 0.0, "instances": []}
        xxgkami = xxgkami_view()
        xxgkami_health = getattr(mgr(request), "xxgkami_health", None)
        xxgkami["health"] = xxgkami_health() if xxgkami_health is not None else {
            "ok": None, "error": "", "checked_at": 0.0, "instances": [],
        }
        return {
            "dry_run": settings.dry_run,
            "auto_reply": {
                "enabled": settings.auto_reply_enabled,
                "delay": settings.auto_reply_delay,
            },
            "max_order_cny": settings.max_order_cny,
            "k2018": k2018,
            "xxgkami": xxgkami,
            "social": social_view(),
            "minidaily": minidaily_view(),
        }

    @app.post("/api/k2018/check", dependencies=guard)
    async def check_k2018_health(request: Request) -> dict[str, Any]:
        """手动检测 2018K 连接；不会启动定时轮询。"""
        manager = mgr(request)
        checker = getattr(manager, "check_k2018_health", None)
        if checker is not None:
            return await checker()
        health = getattr(manager, "k2018_health", None)
        if health is not None:
            return health()
        return {"ok": None, "error": "", "checked_at": 0.0, "instances": []}

    @app.post("/api/xxgkami/check", dependencies=guard)
    async def check_xxgkami_health(request: Request) -> dict[str, Any]:
        """仅校验实例密钥与连接，不创建或核销卡密。"""
        checker = getattr(mgr(request), "check_xxgkami_health", None)
        if checker is not None:
            return await checker()
        health = getattr(mgr(request), "xxgkami_health", None)
        return health() if health is not None else {
            "ok": None, "error": "", "checked_at": 0.0, "instances": [],
        }

    @app.put("/api/config/xxgkami", dependencies=guard)
    async def save_xxgkami_config(payload: XXGKamiConfigIn, request: Request) -> dict[str, Any]:
        """先全量校验，再一次落库；空密钥只按相同实例 ID 保留。"""
        base = payload.api_base.strip().rstrip("/") or settings.xxgkami_api_base
        try:
            parsed_base = urlsplit(base)
            valid_base = (
                parsed_base.scheme in {"http", "https"} and bool(parsed_base.hostname)
                and not (parsed_base.username or parsed_base.password or parsed_base.query or parsed_base.fragment)
            )
        except ValueError:
            valid_base = False
        if not valid_base:
            raise HTTPException(status_code=400, detail="小小怪地址必须是有效的 http(s) 地址，不能包含凭据或查询参数")
        existing = {item.instance_id: item for item in settings.xxgkami_instances}
        seen_names: set[str] = set()
        seen_ids: set[str] = set()
        rows: list[dict[str, str]] = []
        for index, item in enumerate(payload.instances, 1):
            name, instance_id = item.name.strip(), item.instance_id.strip()
            if not name or name.casefold() in seen_names:
                raise HTTPException(status_code=400, detail=f"第 {index} 条实例名称为空或重复")
            if not re.fullmatch(r"[A-Za-z0-9]{16}", instance_id):
                raise HTTPException(status_code=400, detail=f"第 {index} 条实例 ID 必须是 16 位字母数字，区分大小写")
            if instance_id in seen_ids:
                raise HTTPException(status_code=400, detail=f"第 {index} 条实例 ID 重复")
            old = existing.get(instance_id)
            api_key = item.api_key.strip() or (old.api_key if old else "")
            if not re.fullmatch(r"[0-9a-fA-F]{32}", api_key):
                raise HTTPException(status_code=400, detail=f"第 {index} 条实例需提供 32 位十六进制 API 密钥；新 ID 不能沿用旧 ID 的密钥")
            seen_names.add(name.casefold())
            seen_ids.add(instance_id)
            rows.append({"name": name, "instance_id": instance_id, "api_key": api_key})
        encoded = json.dumps({"api_base": base, "instances": rows}, ensure_ascii=False)
        await database.set_config("xxgkami_config", encoded)
        apply_saved_xxgkami_config({"xxgkami_config": encoded})
        reload = getattr(mgr(request), "reload_xxgkami", None)
        if reload is not None:
            try:
                await reload()
            except Exception:
                logger.error("小小怪配置已保存，但运行连接重载失败")
                return {"ok": True, "reload_ok": False, "xxgkami": xxgkami_view()}
        return {"ok": True, "reload_ok": True, "xxgkami": xxgkami_view()}

    @app.put("/api/config/minidaily", dependencies=guard)
    async def save_minidaily_config(payload: MinidailyConfigIn) -> dict[str, Any]:
        """保存 MiniDaily 专属链接接入配置；地址/密钥留空表示保持原值。"""
        base = (payload.api_base or "").strip().rstrip("/")
        if base and not re.match(r"^https?://", base):
            raise HTTPException(status_code=400, detail="MiniDaily 地址必须以 http:// 或 https:// 开头")
        key = (payload.api_key or "").strip()
        if key and len(key) < 16:
            raise HTTPException(status_code=400, detail="API 密钥长度不对，请从面板设置页复制完整密钥")
        values = {
            "minidaily_api_base": base or settings.minidaily_api_base,
            "minidaily_api_key": "" if payload.clear_key else (key or settings.minidaily_api_key),
        }
        for name, value in values.items():
            await database.set_config(name, value)
        apply_saved_minidaily_config(values)
        return {"ok": True, "minidaily": minidaily_view()}

    @app.put("/api/config/social", dependencies=guard)
    async def save_social_config(payload: SocialConfigIn) -> dict[str, Any]:
        """保存订单自动化开关；默认全部关闭，开启时只处理之后的新订单。"""
        was_any = social_any_enabled()
        now_any = bool(
            payload.auto_flower
            or payload.auto_remind_receipt
            or payload.auto_rate
            or payload.auto_receive_flower
        )
        settings.social_auto_flower = bool(payload.auto_flower)
        settings.social_auto_remind = bool(payload.auto_remind_receipt)
        settings.social_auto_rate = bool(payload.auto_rate)
        settings.social_auto_receive_flower = bool(payload.auto_receive_flower)
        settings.social_rate_content = (payload.rate_content or "").strip()[:500]
        if now_any and (not was_any or not settings.social_since):
            settings.social_since = now_iso()
        values = {
            "social_auto_flower": "1" if settings.social_auto_flower else "0",
            "social_auto_remind": "1" if settings.social_auto_remind else "0",
            "social_auto_rate": "1" if settings.social_auto_rate else "0",
            "social_auto_receive_flower": "1" if settings.social_auto_receive_flower else "0",
            "social_rate_content": settings.social_rate_content,
            "social_since": settings.social_since,
        }
        for key, value in values.items():
            await database.set_config(key, value)
        return social_view()

    @app.put("/api/config/k2018", dependencies=guard)
    async def save_k2018_config(payload: K2018ConfigIn, request: Request) -> dict[str, Any]:
        """面板保存 2018K 接入配置：OpenId、实例增删、可选后台账号。"""
        openid = payload.openid.strip() or settings.k2018_openid
        if not re.fullmatch(r"[0-9a-fA-F]{32}", openid or ""):
            raise HTTPException(status_code=400, detail="OpenId 必须是 32 位十六进制字符串")

        instances: list[K2018Instance] = []
        seen_names: set[str] = set()
        seen_ids: set[str] = set()
        for item in payload.instances:
            name = item.name.strip()
            software_id = item.software_id.strip().upper()
            if not name:
                raise HTTPException(status_code=400, detail="实例名不能为空")
            if re.search(r"[,=;|\n]", name):
                raise HTTPException(status_code=400, detail="实例名不能包含逗号、等号、分号或竖线")
            if not re.fullmatch(r"[0-9A-F]{32}", software_id):
                raise HTTPException(status_code=400, detail=f"实例「{name}」的 softwareId 不是 32 位十六进制")
            if name.casefold() in seen_names:
                raise HTTPException(status_code=400, detail=f"实例名重复：{name}")
            if software_id in seen_ids:
                raise HTTPException(status_code=400, detail=f"softwareId 重复：{software_id}")
            seen_names.add(name.casefold())
            seen_ids.add(software_id)
            instances.append(K2018Instance(name=name, software_id=software_id))

        if payload.clear_admin:
            admin_username = ""
            admin_password = ""
        else:
            admin_username = payload.admin_username.strip() or settings.k2018_admin_username
            admin_password = payload.admin_password or settings.k2018_admin_password
            if bool(admin_username) != bool(admin_password):
                raise HTTPException(
                    status_code=400,
                    detail="后台账号和密码必须同时填写；不用自动删卡可以都留空",
                )

        values = {
            "k2018_openid": openid,
            "k2018_instances": ",".join(f"{i.name}={i.software_id}" for i in instances),
            "k2018_admin_username": admin_username,
            "k2018_admin_password": admin_password,
        }
        for key, value in values.items():
            await database.set_config(key, value)
        apply_saved_k2018_config(values)

        # 让已经跑着的 worker 也换到新实例/新账号；换完再关旧连接
        reload = getattr(mgr(request), "reload_k2018", None)
        if reload is not None:
            try:
                await reload()
            except Exception as exc:  # pragma: no cover - 配置已落库，重载失败要能看见
                logger.error("重载 2018K 配置失败：%s", exc)
        return {"ok": True, "k2018": k2018_view()}

    @app.get("/api/status", dependencies=guard)
    async def worker_status(request: Request) -> list[dict[str, Any]]:
        return mgr(request).status()

    @app.exception_handler(RequestValidationError)
    async def config_validation_error(request: Request, exc: RequestValidationError) -> Response:
        if request.url.path == "/api/config/xxgkami":
            # Pydantic 默认会回显 input；列表/结构错误可能包含整条带密钥配置。
            errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                      for error in exc.errors()]
            return JSONResponse(status_code=422, content={"detail": errors})
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
        """兜底 500。

        以前这里把 str(exc) 直接回给前端 —— 上游报错里可能带着 URL、
        SQL、甚至凭据片段，等于把内部细节交给任何一个打开页面的人。
        现在完整堆栈只进日志，前端只拿到一个可以拿去 grep 的编号。
        """
        request_id = uuid.uuid4().hex[:12]
        logger.exception("未处理异常（request_id=%s）%s %s: %s",
                         request_id, request.method, request.url.path, exc)
        return JSONResponse(
            status_code=500,
            content={"detail": f"服务内部错误（request_id={request_id}），请查看服务端日志"},
        )

    return app
