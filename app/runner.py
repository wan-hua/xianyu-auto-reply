"""账号级工作循环：连接 → 收消息 → 决策 → 发货 → 记录。"""

from __future__ import annotations

import asyncio
import logging
import random
import secrets
import time
from typing import Any

from .autoreply import AutoReplyEngine, ReplyDecision
from .client import (
    ConfirmOutcomeUnknown,
    CookieExpired,
    OrderScanIncomplete,
    RiskControl,
    SendOutcomeUnknown,
    TokenExpired,
    XianyuClient,
    XianyuError,
)
from .codec import (
    IncomingMessage,
    buyer_id_from_order,
    buyer_nick_from_order,
    frame_shape,
    is_guide_payload,
    is_ignored,
    is_paid_trigger,
    is_placeholder_name,
    is_trade_content,
    note_unparsed,
    parse_message,
    pick_display_name,
    sync_payloads_detailed,
    unread_sync_chat_id,
)
from .config import k2018_ready, settings, social_any_enabled, xxgkami_ready
from .db import Database
from .engine import (
    AUTH_BLOCKED_REASON,
    DeliveryEngine,
    days_from_amount,
    parse_price_tiers,
    pick_price_tier,
    render,
)
from .minidaily import MiniDailyClient, MiniDailyError, MiniDailyInvite
from .money import AmountError, amount_from_order_item, pick_amount
from .social import SocialAutomation, social_event
from .upstream import (
    Provisioned,
    Provisioner,
    UpstreamError,
    UpstreamOutcomeUnknown,
    build_card_label,
)
from .xxgkami import XXGKamiOutcomeUnknown, XXGKamiProvisioner

logger = logging.getLogger(__name__)

#: 断线重连的退避序列（秒），循环使用
BACKOFF = (5, 10, 30, 60, 120)
#: 风控/滑块不是 Cookie 失效，退避要更长，避免把账号越撞越黑
RISK_BACKOFF = (60, 180, 300, 600, 900)

#: 同一条消息处理失败最多撤销 seen 重试几次
SEEN_RETRY_LIMIT = 3
#: 2018K 建卡/查单失败后的重试间隔（秒）；只重试一次，避免连续请求触发上游防护
PROVISION_RETRY_DELAY = 10.0


def _quantity_from_order(order: dict[str, Any] | None) -> int:
    """从订单详情里取购买件数（priceVO.buyNum），缺失按 1。"""
    if not isinstance(order, dict):
        return 1
    price = order.get("priceVO") if isinstance(order.get("priceVO"), dict) else {}
    try:
        return max(1, int(float(price.get("buyNum") or 1)))
    except (TypeError, ValueError):
        return 1


def _order_spec_label(order: dict[str, Any] | None) -> str:
    """从订单详情里取商品规格文本（itemVO.itemInfoLines 的「规格」行）。"""
    if not isinstance(order, dict):
        return ""
    item = order.get("itemVO") if isinstance(order.get("itemVO"), dict) else {}
    if not item and isinstance(order.get("item"), dict):
        item = order["item"]
    lines = item.get("itemInfoLines")
    if isinstance(lines, dict):
        lines = [lines]
    if not isinstance(lines, list):
        return ""
    values: list[str] = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        key = str(line.get("key") or "").strip()
        value = str(line.get("value") or "").strip()
        if value and key in ("规格", "商品规格", "SKU", "sku", "属性"):
            values.append(value)
    return " / ".join(values)


def _pick_tier_for_order(
    tiers: list[dict[str, Any]], order: dict[str, Any] | None, amount_cny: float | None
) -> dict[str, Any] | None:
    """优先按订单里的规格文本匹配档位，匹配不到再按实付金额。"""
    label = _order_spec_label(order)
    if label:
        normalized = "".join(label.split()).lower()
        for tier in tiers:
            if "".join(str(tier.get("label") or "").split()).lower() == normalized:
                return tier
    return pick_price_tier(tiers, amount_cny)


def _pick_gift_tier(
    tiers: list[dict[str, Any]], order: dict[str, Any] | None, amount_cny: float
) -> dict[str, Any] | None:
    """吧唧优先按已购规格匹配；没有规格时只接受唯一的价格候选。"""
    order = order or {}
    sources = [order] + [
        order[key] for key in ("commonData", "itemVO", "item")
        if isinstance(order.get(key), dict)
    ]
    sku_ids = {
        str(source[key]).strip()
        for source in sources for key in ("skuId", "sku_id")
        if source.get(key) is not None and str(source[key]).strip()
    }
    label = "".join(_order_spec_label(order).split()).lower()
    labels = [
        tier for tier in tiers
        if label and "".join(str(tier.get("label") or "").split()).lower() == label
    ]
    if sku_ids:
        if len(sku_ids) != 1:
            return None
        matches = [tier for tier in tiers if str(tier.get("sku_id") or "").strip() in sku_ids]
        if len(matches) != 1 or (labels and matches[0] not in labels):
            return None
        return matches[0]
    if label:
        return labels[0] if len(labels) == 1 else None

    exact = [tier for tier in tiers if abs(float(tier["price"]) - amount_cny) <= 0.011]
    if exact:
        return exact[0] if len(exact) == 1 else None
    nearest = pick_price_tier(tiers, amount_cny)
    if nearest is None:
        return None
    distance = abs(float(nearest["price"]) - amount_cny)
    candidates = [
        tier for tier in tiers
        if abs(abs(float(tier["price"]) - amount_cny) - distance) < 1e-9
    ]
    return nearest if len(candidates) == 1 else None


def _tier_accounts(tier: dict[str, Any] | None) -> int:
    """账号池档位每件发多少个账号；accounts 缺失时兼容旧规则用 days。"""
    if not isinstance(tier, dict):
        return 0
    for key in ("accounts", "days"):
        try:
            value = int(float(tier.get(key) or 0))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0


def _preview(text: str, limit: int = 120) -> str:
    """日志里只放前一小段，长话术文案打全会把日志刷爆。"""
    one_line = " ".join(str(text or "").split())
    if len(one_line) <= limit:
        return one_line
    return one_line[:limit] + f"…（共 {len(one_line)} 字）"


def _epoch_ms(value: Any) -> int:
    """把秒/毫秒时间戳统一成毫秒；解析不了返回 0。"""
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if 0 < number < 10**12:
        number *= 1000
    return number


class AccountWorker:
    """把数据库里的一个账号跑成一条常驻任务。"""

    def __init__(self, db: Database, account: dict[str, Any], engine: DeliveryEngine,
                 provisioner: Provisioner | None = None,
                 reply_engine: AutoReplyEngine | None = None,
                 xxgkami_provisioner: XXGKamiProvisioner | None = None) -> None:
        self.db = db
        self.account = account
        self.account_id = int(account["id"])
        self.name = account["name"]
        self.engine = engine
        self.provisioner = provisioner
        self.xxgkami_provisioner = xxgkami_provisioner
        #: 商品 / 关键词自动回复。和发货互不干扰，两条路各自独立判断。
        self.reply_engine = reply_engine or AutoReplyEngine(db)
        self.client: XianyuClient | None = None
        self.status = "idle"
        self.last_error = ""
        self._task: asyncio.Task[None] | None = None
        #: 订单轮询兜底任务（IM 推送丢了也能发货）
        self._poll_task: asyncio.Task[None] | None = None
        #: 会话列表轮询兜底任务（推送里拿不到正文时靠它收消息）
        self._msg_poll_task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        #: 「该去查一次待发货订单了」的信号。推送本身解析不出正文（实测大多如此），
        #: 但「有推送」是「可能刚有人拍下」最便宜的线索，用它提前叫醒轮询。
        self._poll_wakeup = asyncio.Event()
        self._last_poll_at = 0.0
        #: 正在发货中的订单号，防止「推送 + 轮询」同时命中同一单发两次
        self._inflight: set[str] = set()
        #: 会话列表的第一轮只做基线（比连接时刻更早的消息不回）
        self._message_baseline_done = False
        #: 本连接建立的时刻（毫秒），用来区分「历史消息」和「新消息」
        self._connected_at_ms = 0
        #: 已经提示过「收到未读通知但没正文」的会话，避免刷屏
        self._unread_notified: set[str] = set()
        #: (chat_key, rule_id)：正在发的那条自动回复，防止同一会话被连发两次
        self._replying: set[tuple[str, int]] = set()
        #: 发送结果不确定且无法落下 reply_hit 时，进程内仍禁止重发
        self._reply_uncertain: set[tuple[str, int]] = set()
        #: 在飞的自动回复任务，stop() 时一并取消
        self._reply_tasks: set[asyncio.Task[None]] = set()
        #: order_id -> (取回时刻, 订单详情)，避免同一单查两遍
        self._order_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._hint_task: asyncio.Task[None] | None = None
        #: 推送触发轮询的当前间隔。一直查不到东西就往后翻倍，
        #: 免得闲鱼一直推控制包时把请求量顶到风控线；查到东西就恢复。
        self._hint_gap = settings.order_hint_poll_gap
        #: 这一轮轮询是不是推送叫醒的（决定要不要调整 _hint_gap）
        self._poll_by_hint = False
        #: (买家 id, 昵称)：已经回填过历史记录的，别每条消息都扫一次表
        self._name_backfilled: set[str] = set()
        #: 本次进程是否已经扫过「历史里叫买家」的旧记录
        self._names_repaired = False
        #: (会话:消息 id) -> 处理失败次数，用于撤销 seen 标记限流
        self._seen_failures: dict[str, int] = {}

    # ------------------------------------------------------------ 生命周期

    @property
    def is_running(self) -> bool:
        """后台任务是否还活着（扫码重登后要靠它判断该不该重启）。"""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self.run(), name=f"worker-{self.name}")

    async def stop(self) -> None:
        self._stop.set()
        for task in list(self._reply_tasks):
            task.cancel()
        self._reply_tasks.clear()
        self._replying.clear()
        if self._hint_task is not None:
            self._hint_task.cancel()
            self._hint_task = None
        if self.client is not None and self.client.websocket is not None:
            await self.client.websocket.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: S110 - 见下方说明
                # 停止时任务怎么结束都行（正常退出/异常/被取消），
                # 这里只关心「它已经不再跑了」；真要排查异常，
                # worker 自己已经在 run() 里逐次记过日志了。
                pass
        if self.client is not None:
            await self.client.close()
        self.status = "stopped"

    async def run(self) -> None:
        """主循环：永不为单条消息的异常而退出。

        最容易误判的是 FAIL_SYS_USER_VALIDATE / RGV587：它们是风控/滑块，
        不是 Cookie 失效。老代码把这类响应当成 CookieExpired 直接退出，
        用户只能重新扫码；新 Cookie 又触发同一套风控，于是「总是掉登录」。
        现在单独归类为 RiskControl，长退避后继续重试。
        """
        attempt = 0
        risk_attempt = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                await self._once()
                # 连接活过一分钟才认为这次重连是稳定的，重置退避。
                # 如果刚连上就被服务端断开，也要退避，不能立刻重连狂打接口。
                if time.monotonic() - started > 60:
                    attempt = 0
                    risk_attempt = 0
                else:
                    delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                    attempt += 1
                    logger.warning("[%s] 连接已断开，%ss 后重连", self.name, delay)
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        continue
            except CookieExpired as exc:
                self.status = "cookie_expired"
                self.last_error = str(exc)
                logger.error("[%s] Cookie 真的失效（%s），停止重连；请重新扫码", self.name, exc)
                return
            except RiskControl as exc:
                self.status = "risk_control"
                self.last_error = str(exc)
                delay = RISK_BACKOFF[min(risk_attempt, len(RISK_BACKOFF) - 1)]
                risk_attempt += 1
                logger.warning(
                    "[%s] 触发闲鱼风控/人机验证（不是 Cookie 失效），%ss 后重试：%s",
                    self.name, delay, exc,
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    continue
            except TokenExpired as exc:
                self.status = "token_expired"
                self.last_error = str(exc)
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                logger.warning("[%s] IM token 刷新失败，%ss 后重试：%s", self.name, delay, exc)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status = "error"
                self.last_error = str(exc)
                delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                logger.warning("[%s] 连接异常：%s，%ss 后重连", self.name, exc, delay)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    continue

    async def _persist_cookie(self, cookie: str) -> None:
        """客户端刷新 Cookie 后写回数据库，进程重启也能接着用。"""
        if not cookie or cookie == self.account.get("cookie"):
            return
        self.account["cookie"] = cookie
        await self.db.update_account_cookie(self.account_id, cookie)
        logger.info("[%s] Cookie 已刷新并写回数据库", self.name)

    async def _once(self) -> None:
        started = time.monotonic()
        # 连上之前先把历史里叫「买家」的记录按聊天记录修一遍。
        # 只读本地库、每个账号每次启动跑一次，纯粹是清旧账 —— 新数据
        # 在发货链路上就会补名，不依赖这一步。
        await self._repair_placeholder_names()
        self._connected_at_ms = int(time.time() * 1000)
        self.client = XianyuClient(self.account["cookie"])
        self.client.on_cookie_refresh = self._persist_cookie
        client = self.client
        try:
            ws = await client.connect()
            self.status = "online"
            self.last_error = ""
            self.frames_seen = 0
            self.messages_seen = 0
            logger.info("[%s] 已连接闲鱼 IM（user_id=%s）", self.name, client.user_id)
            # 心跳已经由 client.connect() 在注册前启动，这里只做保活/刷 token
            maintenance = asyncio.create_task(self._maintenance_loop())
            self._poll_task = asyncio.create_task(self._order_poll_loop())
            self._msg_poll_task = asyncio.create_task(self._message_poll_loop())
            try:
                async for raw in ws:
                    await self._on_frame(raw)
            finally:
                maintenance.cancel()
                if self._poll_task is not None:
                    self._poll_task.cancel()
                    self._poll_task = None
                if self._msg_poll_task is not None:
                    self._msg_poll_task.cancel()
                    self._msg_poll_task = None

        finally:
            # 连上不到 20 秒就断、且一帧都没收到：大概率是 token/设备不匹配，
            # 清掉缓存，别让下一次重连继续用同一个坏 token。
            if time.monotonic() - started < 20 and not getattr(self, "frames_seen", 0):
                client.invalidate_im_token()
            await client.close()
            self.client = None
            if self.status == "online":
                self.status = "disconnected"

        # 保活发现 Cookie 已真正过期：把异常抛给 run()，让它停止重连并提示扫码，
        # 不要偷偷用同一个失效 Cookie 再连一次。
        if self.status == "cookie_expired":
            raise CookieExpired(self.last_error or "Cookie 会话已过期")

    async def _maintenance_loop(self) -> None:
        """登录态保活：定期 hasLogin + 随机刷新 _m_h5_tk。

        参考 xianyu-pilot 的调度策略：
          - Cookie 保活 30 分钟一次；
          - _m_h5_tk 每 1.5~2.5 小时随机刷新（避免固定节奏）。
        这样 _m_h5_tk 不会等到过期才临时抱佛脚，长时间挂机也不容易掉登录。
        """
        if self.client is None:
            return
        keepalive_interval = settings.session_keepalive_interval
        refresh_min = settings.m_h5_tk_refresh_min
        refresh_max = settings.m_h5_tk_refresh_max
        next_keepalive = time.monotonic() + keepalive_interval if keepalive_interval > 0 else float("inf")
        next_refresh = (
            time.monotonic() + random.uniform(refresh_min, refresh_max)
            if refresh_max > 0 and refresh_min >= 0
            else float("inf")
        )
        if next_keepalive == float("inf") and next_refresh == float("inf"):
            return

        while True:
            delay = min(next_keepalive, next_refresh) - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

            if time.monotonic() >= next_refresh:
                try:
                    if self.client is not None and await self.client.refresh_m_h5_tk():
                        logger.info("[%s] _m_h5_tk 主动刷新成功", self.name)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[%s] _m_h5_tk 主动刷新失败：%s", self.name, exc)
                next_refresh = time.monotonic() + random.uniform(refresh_min, refresh_max)

            if time.monotonic() >= next_keepalive:
                try:
                    if self.client is not None:
                        await self.client.keepalive()
                        # hasLogin 不能判断登录态，必须再用业务接口自检一次；
                        # 真失效会在 verify_login 里抛 CookieExpired。
                        await self.client.verify_login()
                except CookieExpired as exc:
                    self.status = "cookie_expired"
                    self.last_error = str(exc)
                    logger.warning("[%s] Cookie 保活发现登录态过期：%s", self.name, exc)
                    if self.client is not None and self.client.websocket is not None:
                        await self.client.websocket.close()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[%s] Cookie 保活失败（不影响当前连接）：%s", self.name, exc)
                next_keepalive = time.monotonic() + keepalive_interval

    # ------------------------------------------------------------ 消息处理

    async def _on_frame(self, raw: str | bytes) -> None:
        import json

        if self.client is None or self.client.websocket is None:
            return
        # 收到任何帧都说明连接还活着（心跳循环用它判断是否静默断开）
        mark_inbound = getattr(self.client, "mark_inbound", None)
        if mark_inbound is not None:
            mark_inbound()
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(frame, dict):
            return

        # 任何帧都顺手记一下 sid（/reg 回包里带的，create_chat 要用）
        note_sid = getattr(self.client, "note_sid", None)
        if note_sid is not None:
            note_sid(frame)

        # 先看这是不是我们正在等回包的请求响应（create_chat 之类）
        dispatch = getattr(self.client, "dispatch", None)
        if dispatch is not None and dispatch(frame):
            return

        # 任何推送都要回执，否则会被反复重推。
        # 注意只回显 mid/sid/app-key/ua/dt 五个头（见 client.ack）：
        # 参考实现曾因回显全部 headers 被服务端 11 秒后 1006 断连。
        try:
            await self.client.ack(self.client.websocket, frame)
        except Exception as exc:  # 回执失败不影响后续处理
            logger.debug("[%s] 回执失败（不影响后续处理）：%s", self.name, exc)

        self.frames_seen = getattr(self, "frames_seen", 0) + 1
        # 收到推送 = 可能刚有人下单。正文解析不出来也不要紧，让轮询立刻补一次。
        self._hint_poll()
        payloads, failures = sync_payloads_detailed(frame)
        if payloads and self.frames_seen <= 3:
            logger.info("[%s] 收到推送帧 #%s，内含 %s 条负载", self.name, self.frames_seen, len(payloads))
        if failures:
            # 以前这类 data 会被静默跳过，于是「闲鱼改版了」和「没人发消息」
            # 在日志里长得一模一样。现在至少能看见「有东西来了但解不开」。
            logger.warning("[%s] 这一帧里有 %s 条负载解不开（%s）：%s",
                           self.name, len(failures), frame_shape(frame),
                           "；".join(f"#{i} {err}" for i, err in failures[:3]))
        if not payloads:
            if self.frames_seen <= 3:
                logger.info("[%s] 收到不含业务负载的帧 #%s：%s",
                            self.name, self.frames_seen, frame_shape(frame))
            else:
                logger.debug("[%s] 收到不含业务负载的帧：%s", self.name, frame_shape(frame))
        for payload in payloads:
            try:
                await self._handle_payload(payload)
            except Exception as exc:  # 单条坏消息不该拖垮连接
                logger.exception("[%s] 处理消息出错：%s", self.name, exc)

    async def _handle_payload(self, payload: dict[str, Any]) -> None:
        import json as _json

        msg = parse_message(payload, my_id=self.client.user_id if self.client else "")
        if msg is None:
            chat_id = unread_sync_chat_id(payload)
            if chat_id:
                # 只有会话 ID、没有正文的未读通知：买家确实发了消息，
                # 只是正文不在这次推送里。这条日志是排查「自动回复不生效」的关键 ——
                # 有它就说明推送通了、是我们的解析或注册位点有问题，而不是没人在说话。
                if chat_id not in self._unread_notified:
                    self._unread_notified.add(chat_id)
                    logger.warning(
                        "[%s] 会话 %s 有新消息，但这一帧只有未读标记、没有正文 —— "
                        "推送通得到，正文没拿到（注册位点或推送格式问题）",
                        self.name, chat_id,
                    )
                else:
                    logger.debug("[%s] 会话 %s 未读通知（无正文）", self.name, chat_id)
                return
            # 会话引导（contentType=8）是已知噪声，不 dump 也不留痕
            if not is_guide_payload(payload):
                if settings.debug_payload:
                    logger.info("[%s][DUMP-未解析] %s", self.name,
                                _json.dumps(payload, ensure_ascii=False)[:2000])
                note_unparsed(payload)
            return
        if self.client and msg.sender_id == self.client.user_id:
            return

        if settings.debug_payload:
            logger.info("[%s][DUMP-已解析] content=%r item=%s order=%s 原文=%s",
                        self.name, msg.content[:60], msg.item_id, msg.order_id,
                        _json.dumps(payload, ensure_ascii=False)[:1200])

        await self._process_incoming(msg)

    async def _process_incoming(self, msg: IncomingMessage, *,
                                allow_auto_reply: bool = True) -> asyncio.Task[None] | None:
        """去重 → 处理；处理异常时撤销 seen 标记，下一轮可重试。"""
        seen_key = f"{msg.chat_id}:{msg.message_id}" if msg.message_id else ""
        if seen_key:
            if await self.db.messages_seen(self.account_id, [seen_key]):
                logger.debug("[%s] 消息 %s 已处理过，跳过", self.name, seen_key)
                return None
            await self.db.mark_messages_seen(self.account_id, [seen_key])
        try:
            return await self._handle_incoming(msg, allow_auto_reply=allow_auto_reply)
        except BaseException:
            await self._forget_seen(seen_key)
            raise

    async def _forget_seen(self, seen_key: str) -> None:
        """异常路径撤销去重标记；同一条消息连续失败超过 3 次就放弃。"""
        if not seen_key:
            return
        attempts = self._seen_failures.get(seen_key, 0) + 1
        if len(self._seen_failures) > 500:
            self._seen_failures.clear()
        self._seen_failures[seen_key] = attempts
        if attempts > SEEN_RETRY_LIMIT:
            logger.error("[%s] 消息 %s 已连续失败 %s 次，放弃重试",
                         self.name, seen_key, attempts)
            return
        try:
            await self.db.unmark_messages_seen(self.account_id, [seen_key])
            logger.warning("[%s] 消息 %s 处理失败，已撤销去重标记，下一轮重试（第 %s 次）",
                           self.name, seen_key, attempts)
        except Exception as exc:
            logger.warning("[%s] 撤销消息 %s 的去重标记失败：%s", self.name, seen_key, exc)

    async def _handle_incoming(self, msg: IncomingMessage, *,
                               allow_auto_reply: bool = True) -> asyncio.Task[None] | None:
        """一条买家消息的完整处理：记流水 → 自动回复 → 评估发货。"""
        seen_key = f"{msg.chat_id}:{msg.message_id}" if msg.message_id else ""

        # 旧会话保护：推送通道也可能补发很久以前的消息。
        # 超过保护窗口的消息只当没看见，不记流水、不自动回复、不触发发货。
        if self._is_stale_message(msg.created_at):
            logger.debug("[%s] 忽略超过旧会话保护期的消息：%s", self.name, seen_key)
            return None

        # 这些系统交易消息（收货、评价、确认卡片）只做流水/社交动作，
        # 绝不能命中商品或关键词自动回复，免得给买家回一句「在的」。
        if msg.is_system_card or is_trade_content(msg.content):
            allow_auto_reply = False

        # 交易卡片本身不带昵称（reminderTitle 是「等待你发货」这类标题），
        # 先按「聊天记录」把真名找回来，再落库 —— 顺序反了的话这条流水
        # 会永久停在「买家」上，而 2018K 的卡密备注正是拿它拼的。
        await self._resolve_buyer_name(msg)

        await self.db.log_message(
            account_id=self.account_id,
            chat_id=msg.chat_id,
            sender_id=msg.sender_id,
            sender_name=msg.sender_name,
            item_id=msg.item_id,
            order_id=msg.order_id,
            content=msg.content,
            kind="incoming",
            msg_type="trade" if (msg.is_system_card or is_trade_content(msg.content)) else "chat",
        )
        await self._handle_social_event(msg)
        if is_ignored(msg.content):
            logger.debug("[%s] 忽略系统消息：%s", self.name, msg.content)
            return None

        logger.info("[%s] 收到 %s(%s) 关于商品 %s 的消息：%s",
                    self.name, msg.sender_name, msg.sender_id, msg.item_id or "-", msg.content)

        # 自动回复在这之前走：买家问「在吗」不用等到发货逻辑走完才有人搭理。
        # 返回的任务由调用方决定要不要等 —— 收帧循环不能等（会卡住紧随其后的
        # 付款卡片），拉取路径可以等（保证同一会话的回复按顺序发出去）。
        reply_task = await self._maybe_auto_reply(msg) if allow_auto_reply else None

        # 所有付款触发都必须先去闲鱼核实订单，系统卡片也不例外：
        # 卡片形态只能证明消息像交易卡片，不能证明订单属于当前买家。
        if msg.order_id and is_paid_trigger(msg.content):
            msg.order_verified = await self._verify_order_pending(
                msg.order_id, msg.sender_id, msg=msg
            )

        # 配置成固定文案 / 卡密池的规则在 decide 里就把文案渲染好了，
        # 名字必须在那之前是准的 —— 否则「你好 买家」会直接发给对方。
        # 已经发过货的单不查（重复的付款卡片很常见，没必要为它多打一次接口）。
        if (msg.order_id and is_placeholder_name(msg.sender_name)
                and is_paid_trigger(msg.content)
                and not await self.db.delivered_order_exists(self.account_id, msg.order_id)):
            await self._name_from_cached_order(msg, fetch=True)

        decision = await self.engine.decide(self.account_id, msg)
        if not decision.should_deliver and not msg.item_id and msg.order_id:
            # 付款卡片里常常不带 itemId（只有 orderId）。
            # 规则是按商品配的，不补这一步「按商品匹配」就永远匹配不上。
            item_id = await self._item_id_from_order(msg.order_id)
            if item_id:
                msg.item_id = item_id
                logger.info("[%s] 从订单 %s 补全商品 ID：%s", self.name, msg.order_id, item_id)
                decision = await self.engine.decide(self.account_id, msg)

        if not decision.should_deliver:
            logger.info("[%s] 不发货：%s", self.name, decision.reason)
            if decision.reason == AUTH_BLOCKED_REASON or decision.reason.startswith("缺少订单号"):
                await self._record_blocked(msg, decision.reason)
            return reply_task

        await self._deliver(msg, decision)
        return reply_task

    @staticmethod
    def _is_stale_message(created_at: Any) -> bool:
        """消息本身是否已经超过旧会话保护窗口；0/无时间戳不在这里拦截。"""
        seconds = max(0, int(settings.message_stale_seconds))
        if not seconds:
            return False
        timestamp = _epoch_ms(created_at)
        if not timestamp:
            return False
        return int(time.time() * 1000) - timestamp > seconds * 1000

    async def _handle_social_event(self, msg: IncomingMessage) -> None:
        """用系统交易消息触发求花/提醒/评价，不做订单轮询。"""
        if not social_any_enabled() or not msg.order_id:
            return
        event = social_event(msg.content, msg.is_system_card)
        if not event:
            return
        try:
            await SocialAutomation(
                self.db, self.client, self.account_id, self.name
            ).on_event(msg.order_id, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[%s] 订单 %s 社交动作失败：%s", self.name, msg.order_id, exc)

    async def _resolve_buyer_name(self, msg: IncomingMessage) -> None:
        """把「买家」这种占位名换成真昵称；换到了就把历史流水一起纠正。

        只查本地聊天记录（不额外打接口）：真人发过言的消息里带的就是真名。
        订单接口那条路在 _provision / _fulfil_order 里顺手做 —— 那里本来就要查订单，
        不会为了一句昵称多花一次往返。
        """
        if is_placeholder_name(msg.sender_name):
            known = await self.db.known_buyer_name(self.account_id, msg.sender_id)
            if known:
                msg.sender_name = known
                logger.debug("[%s] 买家 %s 的昵称补全为 %s", self.name, msg.sender_id, known)
            elif msg.order_id and (msg.is_system_card or is_trade_content(msg.content)):
                # 交易卡片/收货提醒的 sender_id 可能是通知服务号，不能只靠它。
                # 订单详情里有权威的买家昵称和买家 ID，按订单补一次。
                await self._name_from_cached_order(msg, fetch=True)
            if is_placeholder_name(msg.sender_name):
                return
        await self._remember_buyer_name(msg.sender_id, msg.sender_name)

    async def _repair_placeholder_names(self) -> None:
        """启动时扫一遍「还叫买家」的旧记录，用聊天记录里的真名纠正（一次）。"""
        if self._names_repaired:
            return
        self._names_repaired = True
        try:
            changed = await self.db.repair_placeholder_buyer_names(self.account_id)
        except Exception as exc:  # 清旧账失败不影响收消息
            logger.warning("[%s] 修复历史买家昵称失败：%s", self.name, exc)
            return
        if changed:
            logger.info("[%s] 已按聊天记录修复 %s 条「买家」占位的记录", self.name, changed)

    async def _remember_buyer_name(self, buyer_id: str, name: str) -> None:
        """拿到真名后回填历史记录（同一个人只做一次）。"""
        if not buyer_id or is_placeholder_name(name):
            return
        key = f"{buyer_id}:{name}"
        if key in self._name_backfilled:
            return
        self._name_backfilled.add(key)
        try:
            changed = await self.db.backfill_buyer_name(self.account_id, buyer_id, name)
        except Exception as exc:  # 回填失败不影响这次发货
            logger.debug("[%s] 回填买家昵称失败：%s", self.name, exc)
            return
        if changed:
            logger.info("[%s] 买家 %s 的昵称「%s」已回填 %s 条历史记录",
                        self.name, buyer_id, name, changed)

    async def _name_from_order(self, msg: IncomingMessage, order: dict[str, Any] | None) -> None:
        """订单里带的是权威昵称（buyerInfoVO.userNick），拿它补当前消息与历史。"""
        if not order or not is_placeholder_name(msg.sender_name):
            return
        nick = buyer_nick_from_order(order)
        if not nick:
            return
        buyer_id = buyer_id_from_order(order)
        if buyer_id and (msg.is_system_card or is_trade_content(msg.content)):
            # 同一笔交易的卡片可能来自不同通知服务号；统一成真实买家 ID，
            # 消息流水才能按用户聚合，而不是把一张卡当成一个人。
            msg.sender_id = buyer_id
        msg.sender_name = nick
        logger.info("[%s] 买家 %s 的昵称从订单补全为 %s", self.name, msg.sender_id, nick)
        await self._remember_buyer_name(msg.sender_id, nick)
        if msg.order_id:
            changed = await self.db.backfill_buyer_name_by_order(
                self.account_id, msg.order_id, nick, buyer_id=buyer_id
            )
            if changed:
                logger.info("[%s] 订单 %s 的买家名已按订单回填 %s 条记录",
                            self.name, msg.order_id, changed)

    async def _name_from_cached_order(self, msg: IncomingMessage, *, fetch: bool = False) -> None:
        """用订单详情补昵称；默认只捡缓存里的那份。

        为什么不默认去查订单：发货链路上每一跳都是买家多等几百毫秒，
        不该为了一句昵称单独打一次接口。真正需要查订单的那几处
        （金额、商品 ID、订单核实）会顺手把结果放进缓存，这里捡起来用。

        fetch=True 只给一个场景用：这条消息一出就要发货（付款触发语），
        而手上只有「买家」这个名字。配置成固定文案 / 卡密池的规则
        不会查订单金额，缓存里自然也没有，这时候不查就只能把「你好 买家」
        发出去 —— 相比多等一次接口，发错名字更难收场。
        """
        if not msg.order_id or not is_placeholder_name(msg.sender_name):
            return
        cached = self._order_cache.get(msg.order_id)
        if cached is None and fetch:
            await self._find_order_cached(msg.order_id)
            cached = self._order_cache.get(msg.order_id)
        if cached:
            await self._name_from_order(msg, cached[1])

    async def _maybe_auto_reply(self, msg: IncomingMessage) -> asyncio.Task[None] | None:
        """商品 / 关键词自动回复：命中就排一条后台任务，不影响发货链路。

        只在 IM 推送这条路上做：订单轮询造出来的消息不是买家说的话，
        回「在的，拍下自动发货」只会像机器人刷屏。

        发消息故意不 await：自动回复里有个「像人工」的延迟，卡在收帧循环里
        等于让紧随其后的付款卡片多等一秒 —— 那才是真正耽误事的环节。
        返回排出去的任务，方便测试直接 await 它。
        """
        if not settings.auto_reply_enabled:
            return None
        if self.client is None or not msg.chat_id:
            return None
        try:
            decision = await self.reply_engine.decide(self.account_id, msg)
        except Exception as exc:
            logger.warning("[%s] 自动回复判断出错：%s", self.name, exc)
            return None
        if not decision.should_reply:
            logger.debug("[%s] 不自动回复：%s", self.name, decision.reason)
            return None

        claim = (decision.chat_key, int((decision.rule or {}).get("id") or 0))
        if claim in self._replying or claim in self._reply_uncertain:
            logger.debug("[%s] 这条自动回复正在发送或结果待核对，跳过重复触发", self.name)
            return None
        self._replying.add(claim)
        task = asyncio.create_task(
            self._send_auto_reply(msg, decision, claim),
            name=f"autoreply-{self.name}",
        )
        self._reply_tasks.add(task)
        task.add_done_callback(self._reply_tasks.discard)
        return task

    async def _record_reply_hit_or_hold(
        self, msg: IncomingMessage, decision: ReplyDecision
    ) -> None:
        """Persist a potentially-sent reply before allowing the rule to run again."""
        rule_id = int((decision.rule or {}).get("id") or 0)
        claim = (decision.chat_key, rule_id)
        self._reply_uncertain.add(claim)
        try:
            await self.db.record_reply_hit(
                self.account_id, msg.sender_id, decision.chat_key, rule_id
            )
        except Exception as exc:
            logger.error("[%s] 自动回复去重状态落盘失败，暂时阻止重复发送：%s", self.name, exc)
        else:
            self._reply_uncertain.discard(claim)

    async def _send_auto_reply(self, msg: IncomingMessage, decision: ReplyDecision,
                               claim: tuple[str, int] | None = None) -> bool:
        """真正把自动回复发出去，并记一次 hit（去重 / 冷却靠它）。"""
        try:
            rule = decision.rule or {}
            delay = settings.auto_reply_delay
            if delay > 0:
                # 秒回看起来太像机器人；留一点「人工」的间隔，也顺便错开连发
                await asyncio.sleep(delay)
            if settings.dry_run:
                logger.warning("[%s][DRY-RUN] 本应自动回复「%s」：%s",
                               self.name, rule.get("name"), _preview(decision.content))
                return False
            if self.client is None:
                return False
            try:
                await self.client.send_text_safe(msg.chat_id, msg.sender_id, decision.content)
            except SendOutcomeUnknown as exc:
                logger.error("[%s] 自动回复发送结果未知：%s", self.name, exc)
                await self._record_reply_hit_or_hold(msg, decision)
                return False
            except asyncio.CancelledError:
                # 取消发生在 WebSocket 写入等待中时，平台仍可能已接收消息。
                await self._record_reply_hit_or_hold(msg, decision)
                raise
            except XianyuError as exc:
                logger.error("[%s] 自动回复发送失败：%s", self.name, exc)
                return False

            await self._record_reply_hit_or_hold(msg, decision)
            await self.db.log_message(
                account_id=self.account_id, chat_id=msg.chat_id, sender_id=msg.sender_id,
                sender_name=msg.sender_name, item_id=msg.item_id, order_id=msg.order_id,
                content=decision.content, kind="outgoing",
            )
            logger.info("[%s] 已自动回复 %s：%s", self.name, msg.sender_name, decision.reason)
            return True
        finally:
            if claim is not None:
                self._replying.discard(claim)

    # ------------------------------------------------ 拉取式收消息（兜底）

    async def _message_poll_loop(self) -> None:
        """定期拉会话列表补消息 —— 推送只负责快，「一定有」靠这里。

        线上实测：连接正常、心跳正常时，syncPushPackage 里可能只有会话引导
        （contentType=8）和「某会话有新消息」的未读标记，**正文一个字都不给**。
        那类推送以前在日志里表现为「收到无法解析的负载」，看起来像没人说话，
        实际是推送通道本身不带正文。

        /r/Conversation/listNewestPagination 每次都能拿到每个会话的最后一条消息，
        所以这里按固定间隔拉一次，把「最后一条」当新消息处理，靠 messageId 去重。
        """
        interval = settings.message_poll_interval
        if interval <= 0:
            return
        # 启动先拉一次：断线期间别人发的消息不该等到下一个周期
        while True:
            try:
                await self._poll_recent_messages()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[%s] 拉取会话消息失败：%s", self.name, exc)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    async def _poll_recent_messages(self) -> int:
        """拉一次会话列表，把有新动静的会话补一遍消息；返回处理了几条。"""
        if self.client is None:
            return 0
        assert self.client is not None
        try:
            conversations = await self.client.list_recent_conversations(
                settings.message_poll_limit
            )
        except XianyuError as exc:
            logger.warning("[%s] 拉会话列表失败：%s", self.name, exc)
            return 0
        if not conversations:
            return 0

        keys = [self._message_key(c, c.get("message_id")) for c in conversations]
        seeking_baseline = not self._message_baseline_done
        seen = await self.db.messages_seen(self.account_id, keys)

        # 旧会话保护：会话最后一条消息已经超过保护窗口，就整段忽略。
        # 不拉历史、不记流水、不自动回复，更不进入发货判断。
        now_ms = int(time.time() * 1000)
        stale_seconds = max(0, int(settings.message_stale_seconds))
        stale_before = now_ms - stale_seconds * 1000 if stale_seconds else 0

        baseline_keys: list[str] = []
        stale_keys: list[str] = []
        todo: list[dict[str, Any]] = []
        for conv, key in zip(conversations, keys, strict=True):
            if key in seen:
                continue
            last_at = _epoch_ms(conv.get("created_at"))
            if stale_before and (not last_at or last_at < stale_before):
                stale_keys.append(key)
                continue
            # 第一轮：比「本连接建立时刻」更早的都是历史消息，只记已读不回。
            # 用时间而不是「第一轮全跳过」，才不会漏掉启动瞬间刚到达的那条。
            if seeking_baseline and last_at < self._connected_at_ms:
                baseline_keys.append(key)
                continue
            todo.append(conv)

        if baseline_keys:
            await self.db.mark_messages_seen(self.account_id, baseline_keys)
        if stale_keys:
            await self.db.mark_messages_seen(self.account_id, stale_keys)
            logger.info("[%s] 跳过 %s 个超过旧会话保护期的会话（最后消息早于 %s 秒前）",
                        self.name, len(stale_keys), stale_seconds)
        if seeking_baseline:
            self._message_baseline_done = True
            logger.info("[%s] 已建立会话基线（%s 个会话），只处理这之后的新消息",
                        self.name, len(conversations))
        if not todo:
            return 0

        # 基线那一轮：比连接时刻更早的历史消息不处理（否则一启动就把旧消息全回一遍）。
        # 之后各轮只靠 messageId 去重 —— 那时「早于连接时刻」也可能是一条没见过的消息。
        min_created_at = self._connected_at_ms if seeking_baseline else 0
        if stale_before:
            # 即使会话最后一条是新消息，历史补拉里夹带的旧消息也不能处理
            min_created_at = max(min_created_at, stale_before)

        # 拉历史是一次 WS 往返，会话多的时候别一次打十几个出去：
        # 优先给「最新有动静」的几个会话补历史，其余只用列表里的最后一条。
        todo.sort(key=lambda c: int(c.get("created_at") or 0), reverse=True)
        max_history = max(0, settings.message_history_conversations)

        handled = 0
        for index, conv in enumerate(todo):
            try:
                with_history = index < max_history
                handled += await self._sync_conversation(
                    conv, min_created_at=min_created_at, with_history=with_history
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 一个会话出错不影响别的会话
                logger.exception("[%s] 处理会话 %s 出错：%s",
                                 self.name, conv.get("chat_id"), exc)
        return handled

    @staticmethod
    def _message_key(conv: dict[str, Any], message_id: str | None) -> str:
        """一条消息的全局唯一键：会话 + 服务端 messageId（没有就退回时间戳）。"""
        return f"{conv.get('chat_id')}:{message_id or conv.get('created_at')}"

    async def _sync_conversation(self, conv: dict[str, Any], *, min_created_at: int = 0,
                                 with_history: bool = True) -> int:
        """会话有新动静：拉一次历史，把漏掉的几条一起处理。

        为什么要拉历史而不是只看「最后一条」：
        买家可能连发两条（「在吗」「发货吗」），或者中间夹着我们自己回的一句，
        只看最后一条就会漏 —— 关键词正好在漏掉的那条上时，规则就「看起来没生效」。
        """
        if self.client is None:
            return 0
        chat_id = str(conv.get("chat_id") or "")
        if not chat_id:
            return 0

        history: list[dict[str, Any]] = []
        if with_history:
            try:
                assert self.client is not None
                result = await self.client.list_conversation_messages(
                    chat_id, limit=settings.message_history_limit
                )
                history = list(result.get("messages") or [])
            except XianyuError as exc:
                logger.debug("[%s] 拉会话 %s 历史失败，退回只看最后一条：%s", self.name, chat_id, exc)
            except Exception as exc:
                logger.debug("[%s] 拉会话 %s 历史异常，退回只看最后一条：%s", self.name, chat_id, exc)

        candidates = history or [conv]
        keys = [self._message_key(conv, m.get("message_id")) for m in candidates]
        seen = await self.db.messages_seen(self.account_id, keys)

        fresh: list[str] = []
        ordered = [
            (m, key) for m, key in zip(candidates, keys, strict=True)
            if key not in seen and int(m.get("created_at") or 0) >= min_created_at
        ]
        # 历史是从新到旧返回的，按时间正序处理，回复顺序才符合对话直觉
        ordered.sort(key=lambda pair: int(pair[0].get("created_at") or 0))

        handled = 0
        for msg_data, key in ordered:
            fresh.append(key)
            if msg_data.get("from_me"):
                # 卖家在手机/网页端发出的消息也要进后台流水，否则只能看到买家
                # 单边对话。这里只记录，不自动回复、不触发发货。
                content = str(msg_data.get("content") or "").strip()
                if content:
                    custom_type = int(msg_data.get("custom_type") or 0)
                    await self.db.log_message(
                        account_id=self.account_id,
                        chat_id=str(msg_data.get("chat_id") or ""),
                        sender_id=self.client.user_id if self.client else "",
                        sender_name="我",
                        item_id=msg_data.get("item_id") or "",
                        order_id=msg_data.get("order_id") or "",
                        content=content,
                        kind="outgoing",
                        msg_type="trade" if custom_type not in (0, 1, 2) else "chat",
                    )
                continue
            if not str(msg_data.get("content") or "").strip():
                continue
            msg = self._to_incoming(msg_data)
            if msg is None:
                continue
            logger.debug("[%s] 拉取到 %s 的消息：%s", self.name, msg.sender_name, msg.content[:60])
            # custom.type 不是 1 就是系统消息（14 提示 / 25 评价 / 26 卡片），别自动回复
            allow_reply = int(msg_data.get("custom_type") or 0) in (1, 0)
            reply_task = await self._process_incoming(msg, allow_auto_reply=allow_reply)
            if reply_task is not None:
                # 同一条会话连发两条时，挨个等回复发完，顺序才对得上
                try:
                    await reply_task
                except Exception as exc:
                    logger.warning("[%s] 自动回复任务失败：%s", self.name, exc)
            handled += 1

        # 没处理到的（自己的消息、系统消息、空内容）也要记账，否则每轮都会重看一遍
        for _, key in zip(candidates, keys, strict=True):
            if key not in fresh:
                fresh.append(key)
        await self.db.mark_messages_seen(self.account_id, fresh)
        if handled:
            # 每个会话一条汇总就够了；逐条 INFO 在活跃账号上会把日志刷满
            logger.info("[%s] 会话 %s（%s）拉到 %s 条新消息",
                        self.name, chat_id,
                        (candidates[0].get("buyer_name") if candidates else "") or "-",
                        handled)
        return handled

    def _to_incoming(self, data: dict[str, Any]) -> IncomingMessage | None:
        sender_id = str(data.get("buyer_id") or "")
        if not sender_id:
            return None
        # custom_type：1 真人文本、2 图片、0 未知；其余都是系统消息/卡片
        try:
            custom_type = int(data.get("custom_type") or 0)
        except (TypeError, ValueError):
            custom_type = 0
        return IncomingMessage(
            chat_id=str(data.get("chat_id") or ""),
            sender_id=sender_id,
            sender_name=pick_display_name(data.get("buyer_name")),
            content=str(data.get("content") or ""),
            item_id=data.get("item_id") or None,
            order_id=data.get("order_id") or None,
            created_at=int(data.get("created_at") or 0),
            raw=data.get("raw") or {},
            message_id=str(data.get("message_id") or ""),
            quantity=int(data.get("quantity") or 1),
            is_system_card=custom_type not in (0, 1, 2),
        )

    async def _order_poll_loop(self) -> None:
        """定期扫「待发货」订单 —— IM 推送丢了也能兜底发货。

        为什么需要它：闲鱼的消息推送会因为断线、风控、版本变更而漏。
        订单状态是「拉」得到的，比推送可靠。两者互补，且都靠 delivered 去重。

        延迟 = 轮询间隔。所以这里不只用 sleep：收到任何推送都会
        （节流后）把这一觉叫醒，实际发货就从「等一轮」变成「等一两秒」。
        """
        interval = settings.order_poll_interval
        if interval <= 0:
            return
        base_gap = settings.order_hint_poll_gap
        while True:
            # 连上就先查一次：断线期间成交的订单不该再多等一个间隔
            self._poll_wakeup.clear()
            by_hint = self._poll_by_hint
            self._poll_by_hint = False
            try:
                found = await self._poll_pending_orders()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[%s] 订单轮询出错：%s", self.name, exc)
                found = 0
            self._tune_hint_gap(found, by_hint, base_gap, interval)
            try:
                await asyncio.wait_for(self._poll_wakeup.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def _tune_hint_gap(self, found: int, by_hint: bool, base_gap: float, interval: int) -> None:
        """按「这次查到东西没有」调推送触发的节流窗口。

        查到单 → 恢复成配置值，下一单照样快；
        推送叫醒却什么都没有 → 说明闲鱼推的多半是控制包，翻倍放慢，
        最多放到 30 秒（且不超过正常轮询间隔），不会把接口打成风控。
        """
        if base_gap <= 0:
            return
        if found:
            self._hint_gap = base_gap
        elif by_hint:
            self._hint_gap = min(max(self._hint_gap, base_gap) * 2, max(base_gap, 30.0), float(interval))

    def _hint_poll(self) -> None:
        """收到推送后安排一次「提前轮询」。

        推送正文经常解析不出东西（实测大部分推送都是控制包），
        但「有推送」本身就说明可能刚有人拍下 —— 拿它当轮询的触发器，
        比死等下一个轮询周期划算得多。
        """
        gap = self._hint_gap
        if gap <= 0 or settings.order_poll_interval <= 0:
            return
        delay = self._last_poll_at + gap - time.monotonic()
        if delay <= 0:
            self._poll_by_hint = True
            self._poll_wakeup.set()
            return
        # 刚查过没多久：等节流窗口过去再补一次，不为每条推送都打一次接口
        task = self._hint_task
        if task is None or task.done():
            self._hint_task = asyncio.create_task(self._wake_up_later(delay))

    async def _wake_up_later(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._poll_by_hint = True
        self._poll_wakeup.set()

    async def _poll_pending_orders(self) -> int:
        """拉一次待发货订单，没发过的就发；返回处理了几单。

        一单里的 mtop 往返（查金额、建会话）是并行的瓶颈，所以
        多张待发货订单同时处理；单张内部仍然是串行，保证顺序清晰。
        """
        if self.client is None:
            return 0
        self._last_poll_at = time.monotonic()
        try:
            pending = await self.client.list_pending_orders()
        except OrderScanIncomplete as exc:
            pending = exc.orders
            logger.warning(
                "[%s] 订单列表扫描不完整，继续处理已读取的 %s 单：%s",
                self.name, len(pending), exc,
            )
        if not pending:
            return 0

        todo: list[dict[str, Any]] = []
        for order in pending:
            order_id = str(order["order_id"])
            if order_id in self._inflight:
                continue
            if await self.db.delivered_order_exists(self.account_id, order_id):
                continue
            # 订单列表里已经带了实付金额，先算好随订单带下去，
            # 后面 _provision 就不用再为同一个订单查一次详情
            if order.get("amount_cny_hint") is None:
                order["amount_cny_hint"] = amount_from_order_item(
                    order.get("raw") or {}, settings.order_amount_unit
                )
            todo.append(order)
        if not todo:
            return 0

        limit = max(1, settings.order_poll_concurrency)
        if limit == 1 or len(todo) == 1:
            delivered = 0
            for order in todo:
                delivered += 1 if await self._fulfil_order(order) else 0
            return delivered

        semaphore = asyncio.Semaphore(limit)

        async def run_one(order: dict[str, Any]) -> bool:
            async with semaphore:
                try:
                    return await self._fulfil_order(order)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[%s] 订单 %s 处理失败：%s", self.name, order["order_id"], exc)
                    return False

        results = await asyncio.gather(*(run_one(order) for order in todo))
        return sum(1 for ok in results if ok)

    async def _fulfil_order(self, order: dict[str, Any]) -> bool:
        """按订单（而不是按聊天消息）触发发货。返回这单是否真的发出去了。

        关键差别：订单里没有 chat_id，通常要先 create_chat 拿会话 ID 再发消息。
        但如果这个买家之前为这个商品发过消息，数据库里就有现成的会话 ——
        省掉一次 WS 往返（实测 300~600ms），也少一个可能失败的环节。
        """
        assert self.client is not None
        order_id = str(order["order_id"])
        buyer_id = order.get("buyer_id") or ""
        item_id = order.get("item_id") or ""
        if not buyer_id:
            logger.error("[%s] 订单 %s 缺少买家 ID，无法发货", self.name, order_id)
            return False
        # 认领必须发生在第一个 await 之前：协程一路跑到第一个 await 才让出，
        # 所以「检查 + 登记」在这一刻是原子的，不会两个人同时拿到同一单。
        if order_id in self._inflight:
            logger.debug("[%s] 订单 %s 正在处理中，跳过重复触发", self.name, order_id)
            return False
        self._inflight.add(order_id)
        try:
            return await self._fulfil_order_inner(order, order_id, buyer_id, item_id)
        finally:
            self._inflight.discard(order_id)

    async def _fulfil_order_inner(self, order: dict[str, Any], order_id: str,
                                  buyer_id: str, item_id: str) -> bool:
        msg = IncomingMessage(
            chat_id="",  # 需要时下面补上
            sender_id=buyer_id,
            sender_name=(
                pick_display_name(order.get("buyer_name"), fallback="")
                or buyer_nick_from_order(order.get("raw"))
                or "买家"
            ),
            content="[订单待发货]",
            item_id=item_id or None,
            order_id=order_id,
            created_at=0,
            raw=order.get("raw") or {},
            amount_cny_hint=order.get("amount_cny_hint"),
            quantity=int(order.get("quantity") or 1),
        )

        decision = await self.engine.decide_order(self.account_id, msg)
        if not decision.should_deliver:
            logger.info("[%s] 订单 %s 跳过：%s", self.name, order_id, decision.reason)
            return False
        rule = decision.rule or {}

        try:
            chat_id, chat_error = await self._resolve_chat(buyer_id, item_id)
        except BaseException:
            await self._release_leased_card_safely(msg, decision)
            raise
        if chat_id is None:
            logger.error("[%s] 订单 %s 创建会话失败：%s", self.name, order_id, chat_error)
            # 决策阶段已锁住全部卡密，没发出去就全部还回库存。
            cleanup_errors = await self._release_leased_card_safely(msg, decision)
            if not cleanup_errors:
                await self._record_failure(msg, rule, "创建会话失败：" + str(chat_error))
            return False
        msg.chat_id = chat_id

        return await self._deliver(msg, decision, claimed=True)

    async def _find_order_cached(self, order_id: str, *, fresh: bool = False) -> dict[str, Any] | None:
        """查订单详情，同一个订单在 TTL 内只查一次。

        一单要查两次：付款卡片只带 orderId 时先补商品 ID，上游模式再取金额。
        同一次订单、同一个接口，没有理由打两遍 —— 每次往返 300~700ms。
        """
        if self.client is None:
            return None
        ttl = settings.order_cache_ttl
        if ttl > 0 and not fresh:
            cached = self._order_cache.get(order_id)
            if cached is not None and (time.monotonic() - cached[0]) < ttl:
                return cached[1]
        try:
            order = await self.client.find_order(order_id)
        except XianyuError as exc:
            logger.warning("[%s] 查订单 %s 失败：%s", self.name, order_id, exc)
            return None
        if ttl > 0:
            self._order_cache[order_id] = (time.monotonic(), order)
            if len(self._order_cache) > 200:
                # 只留最近用过的那些，别让缓存无限长
                for key in sorted(self._order_cache, key=lambda k: self._order_cache[k][0])[:100]:
                    self._order_cache.pop(key, None)
        return order

    async def _resolve_chat(self, buyer_id: str, item_id: str) -> tuple[str | None, str]:
        """拿到能和买家说话的会话 ID：先查库，查不到再走 WS 建会话。

        库里有现成的就直接用（省一次往返，也少一个会失败的环节）；
        没有才 create_chat。
        """
        cached = await self.db.last_chat_id(self.account_id, buyer_id, item_id)
        if cached:
            logger.debug("[%s] 复用已有会话 %s（买家 %s）", self.name, cached, buyer_id)
            return cached, ""
        assert self.client is not None
        try:
            chat_id = await self.client.create_chat(buyer_id, item_id)
        except XianyuError as exc:
            return None, str(exc)
        return chat_id, ""

    #: 闲鱼订单列表里「可以发货」的状态。别的（待付款/已发货/交易关闭/退款中…）一律不发。
    SHIPPABLE_ORDER_STATUS = frozenset({"待发货", "等待卖家发货"})

    async def _verify_order_pending(
        self, order_id: str, buyer_id: str, *, msg: IncomingMessage | None = None
    ) -> bool:
        """去闲鱼查这个订单，确认「真的付款了、确实等我发货、而且是这个买家」。

        为什么必须查：发货的触发条件以前是「消息正文里有没有『我已付款』」。
        买家自己在聊天框里打下这句话，也是一个合法的文本消息 ——
        不核订单就等于谁都能白拿卡密和 Key。

        顺便挡住另一种误发：卡片自带的 buyer id 和订单真正的买家对不上
        （多端同步、转发、脏数据），那种单发出去就是发给错的人。
        """
        if self.client is None or not hasattr(self.client, "find_order"):
            logger.error("[%s] 客户端不支持查订单，无法核实订单 %s，拒绝发货",
                         self.name, order_id)
            return False
        order = await self._find_order_cached(order_id)
        if not order:
            # 订单列表偶尔延迟；先重试一次，避免把「刚付款、列表还没刷新」
            # 误判成伪造请求。重试仍查不到才拒绝。
            logger.warning("[%s] 订单 %s 查不到，%s 秒后重试一次",
                           self.name, order_id, PROVISION_RETRY_DELAY)
            await asyncio.sleep(PROVISION_RETRY_DELAY)
            order = await self._find_order_cached(order_id, fresh=True)
        if not order:
            logger.warning("[%s] 订单 %s 查不到，不能只凭聊天文本发货", self.name, order_id)
            return False

        common = order.get("commonData") if isinstance(order.get("commonData"), dict) else {}
        status = str(common.get("orderStatus") or "").strip()
        if status not in self.SHIPPABLE_ORDER_STATUS:
            logger.warning("[%s] 订单 %s 状态是「%s」，不是待发货，跳过", self.name, order_id, status or "未知")
            return False

        # 订单里带的买家 id 才是权威的；两边都有却对不上就不发
        buyer = order.get("buyerInfoVO") if isinstance(order.get("buyerInfoVO"), dict) else {}
        order_buyer = str(buyer.get("buyerId") or "").strip()
        if order_buyer and buyer_id and order_buyer != str(buyer_id):
            logger.warning("[%s] 订单 %s 属于买家 %s，与消息里的 %s 不一致，跳过",
                           self.name, order_id, order_buyer, buyer_id)
            return False

        if order_buyer and not buyer_id:
            logger.warning("[%s] 订单 %s 有买家 ID 但消息里没有，跳过", self.name, order_id)
            return False

        quantity = _quantity_from_order(order)
        if msg is not None:
            msg.quantity = quantity
        logger.info("[%s] 订单 %s 已核实（%s，%s 件），允许发货",
                    self.name, order_id, status, quantity)
        return True

    async def _item_id_from_order(self, order_id: str) -> str | None:
        """从订单详情里取商品 ID（付款卡片往往只带 orderId）。"""
        order = await self._find_order_cached(order_id)
        if not order:
            return None
        common = order.get("commonData") if isinstance(order.get("commonData"), dict) else {}
        for key in ("itemId", "item_id"):
            value = common.get(key)
            if value:
                return str(value)
        return None

    async def _deliver(self, msg: IncomingMessage, decision: Any, *, claimed: bool = False) -> bool:
        """发货入口：保证同一订单不会被并发发两次。

        现在有两条路会触发发货（IM 推送、订单轮询），推送还会提前叫醒轮询，
        两路撞在同一单上的机会比以前大很多。建 Key、出卡密都是有副作用的动作，
        所以这里先「占坑」：抢到才继续，抢不到说明这一单别人正在发。

        claimed=True 表示调用方（订单轮询）已经占过坑了，别重复占。
        """
        order_key = msg.order_id or ""
        if claimed or not order_key:
            return await self._deliver_once(msg, decision)
        if order_key in self._inflight:
            logger.info("[%s] 订单 %s 正在发货中，跳过这次重复触发", self.name, order_key)
            await self._release_leased_card_safely(msg, decision)
            return False
        self._inflight.add(order_key)
        try:
            return await self._deliver_once(msg, decision)
        finally:
            self._inflight.discard(order_key)

    async def _deliver_once(self, msg: IncomingMessage, decision: Any) -> bool:
        """执行一次发货，并保证「没发出去就一定把卡密还回库存」。

        决策阶段（engine._materialize）已经把卡 take_card → sold 了。
        这里任何一个分支只要没真正发出去（DRY-RUN、上游失败、发送失败、
        甚至抛异常），都必须把那张卡还回去 —— 否则它会永远停在 sold：
        不会再被任何人取到，也不会出现在任何发货记录里，等于静默丢库存。

        把归还收敛到这一层，是因为这套补偿以前散在四个分支里，
        漏掉任何一个就是一张卡人间蒸发。
        """
        try:
            sent = await self._deliver_once_inner(msg, decision)
        except BaseException:
            if (decision.rule or {}).get("mode") == "xxgkami":
                await self._mark_xxgkami_interrupted(msg)
            elif getattr(decision, "claim_outcome_unknown", False):
                await self._mark_resource_cleanup_failed(
                    msg, decision, ["订单认领提交结果无法核对"]
                )
            elif getattr(decision, "send_outcome_unknown", False) or getattr(
                decision, "message_sent", False
            ) or (
                getattr(decision, "confirm_attempted", False)
                and not getattr(decision, "confirm_result_known", False)
            ) or (
                getattr(decision, "send_attempted", False)
                and not getattr(decision, "send_result_known", False)
            ):
                decision.send_outcome_unknown = True
                await self._mark_send_unknown(msg, decision)
            elif getattr(decision, "confirm_result_known", False) and not getattr(
                decision, "confirm_succeeded", False
            ):
                decision.claim_succeeded = False
                try:
                    await self.db.record_order(
                        account_id=self.account_id, order_id=msg.order_id,
                        status="confirm_failed",
                        detail="平台明确拒绝确认发货；后续清理/状态记录中断，可安全重试",
                    )
                except Exception as record_exc:
                    logger.error("[%s] 确认失败状态补记失败：%s", self.name, record_exc)
            elif getattr(decision, "confirm_succeeded", False) and getattr(
                decision, "send_result_known", False
            ) and not getattr(decision, "message_sent", False):
                try:
                    await self.db.record_order(
                        account_id=self.account_id, order_id=msg.order_id,
                        status="confirmed_send_failed",
                        detail="平台已确认发货，但消息明确未发送；资源保留待人工处理",
                    )
                except Exception as record_exc:
                    logger.error("[%s] 确认后发送失败状态补记失败：%s", self.name, record_exc)
            elif getattr(decision, "send_result_known", False) and not getattr(
                decision, "message_sent", False
            ):
                decision.claim_succeeded = False
                try:
                    await self.db.record_order(
                        account_id=self.account_id, order_id=msg.order_id,
                        status="send_failed", detail="发送接口明确未写入；可安全重试",
                    )
                except Exception as record_exc:
                    logger.error("[%s] 明确发送失败状态补记失败：%s", self.name, record_exc)
            elif getattr(decision, "claim_succeeded", False):
                decision.send_outcome_unknown = True
                await self._mark_send_unknown(
                    msg,
                    decision,
                    detail="；发送前流程中断，已知未调用发送/确认，资源保留待人工核对",
                )
            if not getattr(decision, "message_sent", False) and not getattr(
                decision, "send_outcome_unknown", False
            ) and (
                not getattr(decision, "claim_succeeded", False)
                or (
                    getattr(decision, "confirm_result_known", False)
                    and not getattr(decision, "confirm_succeeded", False)
                )
                or (
                    getattr(decision, "send_result_known", False)
                    and not getattr(decision, "confirm_succeeded", False)
                )
            ):
                await self._release_leased_card_safely(msg, decision)
            raise
        if (
            not sent
            and not getattr(decision, "message_sent", False)
            and not getattr(decision, "send_outcome_unknown", False)
            and not getattr(decision, "confirm_succeeded", False)
        ):
            await self._release_leased_card_safely(msg, decision)
        return sent

    async def _mark_xxgkami_interrupted(self, msg: IncomingMessage) -> None:
        """中断或发送后落盘失败时保留耐久门禁和已经保存的卡串。"""
        try:
            row = await self.db.fetch_one(
                "SELECT status, detail FROM orders WHERE account_id = ? AND order_id = ?",
                (self.account_id, msg.order_id),
            )
            if row is not None and row["status"] == "xxgkami_provisioning":
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id,
                    status="xxgkami_unknown",
                    detail=str(row["detail"] or "")
                    + "；流程中断，建卡/发送结果未知，禁止自动重试，请人工核对",
                )
        except Exception as exc:
            # 原预占行仍在；数据库故障不能触发第二次 create。
            logger.error("[%s] 小小怪中断状态记录失败，保留原预占：%s", self.name, exc)

    async def _revoke_unclaimed_provisioned(
        self, msg: IncomingMessage, decision: Any | None, provisioner: Any,
        provisioned: list[Provisioned],
    ) -> list[str]:
        """Revoke unclaimed upstream cards, finishing compensation after cancellation."""
        async def cleanup() -> list[str]:
            cleanup_errors: list[str] = []
            for item in provisioned:
                try:
                    removed, note = await provisioner.revoke(item)
                except asyncio.CancelledError as exc:
                    removed, note = False, "撤销请求被取消：" + str(exc)
                except Exception as exc:
                    removed, note = False, str(exc)
                if not removed:
                    cleanup_errors.append(
                        f"上游卡密 {item.card_code} 未能自动撤销：{note}"
                    )
            return cleanup_errors

        cleanup_task = asyncio.create_task(cleanup())
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                cleanup_errors = await asyncio.shield(cleanup_task)
                break
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
                if cleanup_task.done():
                    cleanup_errors = cleanup_task.result()
                    break
        if cleanup_errors:
            await self._mark_resource_cleanup_failed(msg, decision, cleanup_errors)
        if cancellation is not None:
            raise cancellation
        return cleanup_errors

    async def _mark_send_unknown(
        self, msg: IncomingMessage, decision: Any, *, detail: str = ""
    ) -> None:
        """发送或确认结果未知时，禁止自动重放。"""
        try:
            row = await self.db.fetch_one(
                "SELECT status, detail FROM orders WHERE account_id = ? AND order_id = ?",
                (self.account_id, msg.order_id),
            )
            if row is not None and row["status"] in {"sending", "send_unknown"}:
                claim_token = getattr(decision, "claim_token", None)
                if claim_token and ("delivery_claim:" + claim_token) not in str(row["detail"] or ""):
                    return
                if row["status"] == "send_unknown":
                    return
                status = "confirm_unknown" if (
                    getattr(decision, "confirm_attempted", False)
                    and not getattr(decision, "confirm_result_known", False)
                    and not getattr(decision, "confirm_succeeded", False)
                ) else "send_unknown"
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id,
                    status=status,
                    detail=str(row["detail"] or "")
                    + (detail or "；发送/确认结果未知，禁止自动重试，请人工核对"),
                )
        except Exception as exc:
            logger.error("[%s] 发送/确认未知状态记录失败，保留原认领：%s", self.name, exc)

    async def _release_leased_card(self, decision: Any) -> list[str]:
        """把决策阶段锁住的卡密全部放回库存（没锁卡就是空操作）。"""
        card_ids = list(getattr(decision, "card_ids", []) or [])
        card_id = getattr(decision, "card_id", None)
        if card_id is not None and card_id not in card_ids:
            card_ids.append(card_id)
        cleanup_errors: list[str] = []
        failed_cards: list[int] = []
        for cid in card_ids:
            try:
                await self.db.release_card(cid)
            except asyncio.CancelledError as exc:
                failed_cards.append(cid)
                cleanup_errors.append(f"卡密 {cid}：{exc}")
                logger.error("[%s] 卡密 %s 回滚被取消，需人工清理：%s", self.name, cid, exc)
            except Exception as exc:
                failed_cards.append(cid)
                cleanup_errors.append(f"卡密 {cid}：{exc}")
                logger.error("[%s] 卡密 %s 回滚失败，需人工清理：%s", self.name, cid, exc)
        if card_ids:
            logger.warning(
                "[%s] 卡密 %s 未发出，已尝试退回库存%s",
                self.name,
                card_ids,
                "；失败卡密 " + str(failed_cards) if failed_cards else "",
            )

        token = getattr(decision, "account_token", None)
        if token:
            try:
                restored = await self.db.release_account_link(token)
            except asyncio.CancelledError as exc:
                cleanup_errors.append(f"账号链接 {token}：{exc}")
                logger.error("[%s] 账号链接 %s 回滚被取消，需人工清理：%s", self.name, token, exc)
            except Exception as exc:
                cleanup_errors.append(f"账号链接 {token}：{exc}")
                logger.error("[%s] 账号链接 %s 回滚失败，需人工清理：%s", self.name, token, exc)
            else:
                decision.account_token = None
                logger.warning("[%s] 账号链接 %s 未发出，%s 个账号已退回池子", self.name, token, restored)
        return cleanup_errors

    async def _release_leased_card_safely(
        self, msg: IncomingMessage, decision: Any
    ) -> list[str]:
        """Finish compensating leased resources even if the caller is cancelled."""
        cleanup_task = asyncio.create_task(self._release_leased_card(decision))
        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                cleanup_errors = await asyncio.shield(cleanup_task)
                break
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
                if cleanup_task.done():
                    cleanup_errors = cleanup_task.result()
                    break
        if cleanup_errors:
            await self._mark_resource_cleanup_failed(msg, decision, cleanup_errors)
        if cancellation is not None:
            raise cancellation
        return cleanup_errors

    async def _mark_resource_cleanup_failed(
        self, msg: IncomingMessage, decision: Any, cleanup_errors: list[str]
    ) -> None:
        """阻止未成功回滚的资源导致同一订单再次消耗库存。"""
        detail = "资源回滚失败，禁止自动重试，请人工清理：" + "；".join(cleanup_errors)
        if not msg.order_id:
            logger.error("[%s] 无订单号，无法阻止重放：%s", self.name, detail)
            return
        try:
            row = await self.db.fetch_one(
                "SELECT status, detail FROM orders WHERE account_id = ? AND order_id = ?",
                (self.account_id, msg.order_id),
            )
            current_status = str(row["status"] or "") if row is not None else ""
            claim_token = getattr(decision, "claim_token", None)
            owns_sending_claim = bool(
                row is not None
                and current_status == "sending"
                and claim_token
                and "delivery_claim:" + claim_token in str(row["detail"] or "")
            )
            protected = {
                "delivered", "sending", "send_unknown", "confirm_unknown",
                "confirmed_send_failed", "resource_cleanup_failed", "upstream_unknown",
                "topup_unknown", "xxgkami_provisioning", "xxgkami_unknown", "xxgkami_manual",
            }
            status = (
                "resource_cleanup_failed" if owns_sending_claim
                else current_status if current_status in protected
                else "resource_cleanup_failed"
            )
            if row is not None:
                detail = str(row["detail"] or "") + "；" + detail
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id,
                    status=status, detail=detail,
                    claim_token=claim_token if owns_sending_claim else None,
                )
            else:
                rule = getattr(decision, "rule", None) or {}
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                    buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                    card_id=getattr(decision, "card_id", None),
                    content=getattr(decision, "content", ""),
                    card_code=getattr(decision, "card_code", None),
                    quantity=getattr(decision, "quantity", 1),
                    status=status, detail=detail,
                )
        except Exception as exc:
            logger.error("[%s] 资源回滚失败状态落盘失败：%s；%s", self.name, exc, detail)

    async def _release_account_token(self, decision: Any, token: str) -> tuple[str, bool]:
        """发货失败时作废链接并退回账号；返回详情文本和回滚是否失败。"""
        if not token:
            return "", False
        try:
            restored = await self.db.release_account_link(token)
        except Exception as exc:
            logger.error("[%s] 账号链接 %s 回滚失败，需人工清理：%s", self.name, token, exc)
            return "；账号链接作废失败，需人工清理：" + str(exc), True
        decision.account_token = None
        logger.warning("[%s] 账号链接 %s 已作废，%s 个账号已退回池子", self.name, token, restored)
        return f"；账号链接已作废，{restored} 个账号已退回池子", False

    async def _deliver_once_inner(self, msg: IncomingMessage, decision: Any) -> bool:
        """真正的发货动作：上游模式先建卡密，再发消息 + 可选确认发货。

        返回是否真的发了出去（DRY-RUN、上游失败、发送失败都算没发）。
        """
        assert self.client is not None
        rule = decision.rule or {}

        # 订单里带的是权威昵称（buyerInfoVO.userNick）。发货链路上这个订单
        # 通常刚查过（缓存里就有），所以不额外打接口；拿到了就先补名字 ——
        # 必须早于下面生成文案和令牌名，否则「你好 买家」和「买家#订单号」
        # 已经发出去了，事后再改也追不回来。
        await self._name_from_cached_order(msg)

        is_xxgkami = rule.get("mode") == "xxgkami"
        # 热切换只影响后续发货；本单创建与补偿始终使用同一个 provider。
        provisioner = self.xxgkami_provisioner if is_xxgkami else self.provisioner
        card_code = decision.card_code
        amount_cny = decision.amount_cny
        days = decision.days
        content = decision.content
        quantity = max(1, int(getattr(decision, "quantity", 1) or 1))
        software_id = str(rule.get("software_id") or "")
        provisioned: list[Provisioned] = []
        invites: list[MiniDailyInvite] = []
        account_token = getattr(decision, "account_token", None)

        # DRY-RUN 必须在最前面拦住：上游/二维码都会产生真实外部资源，不能试跑
        if settings.dry_run:
            if decision.needs_provision:
                logger.warning("[%s][DRY-RUN] 本应查订单 %s 金额 → 按规则换算天数 → 建 %s 卡密 → 发给 %s",
                               self.name, msg.order_id, "小小怪" if is_xxgkami else "2018K",
                               msg.sender_name)
            elif decision.needs_invite:
                if str(rule.get("link_type") or "invite") == "gift":
                    logger.warning("[%s][DRY-RUN] 本应生成 MiniDaily 吧唧赠送链接（%s★）→ 发给 %s",
                                   self.name, rule.get("star") or 0, msg.sender_name)
                else:
                    logger.warning("[%s][DRY-RUN] 本应生成 MiniDaily 入池链接（%s 天）→ 发给 %s",
                                   self.name, days if days is not None else rule.get("fixed_days"),
                                   msg.sender_name)
            elif decision.needs_accounts:
                logger.warning("[%s][DRY-RUN] 本应从账号池取 %s 个账号 → 生成专属链接 → 发给 %s",
                               self.name, quantity, msg.sender_name)
            else:
                logger.warning("[%s][DRY-RUN] 本应发货：%s", self.name, _preview(content))
            return False

        # ---- 卡密模式：查订单金额 → 换算天数 → 对应 provider 建卡密
        if decision.needs_provision:
            prepared = await self._provision(msg, rule, provisioner=provisioner)
            if prepared is None:
                return False
            provisioned, amount_cny, days, content = prepared
            quantity = len(provisioned) or quantity
            card_code = "\n".join(item.card_code for item in provisioned)
            software_id = provisioned[0].software_id if provisioned else software_id
            if is_xxgkami:
                decision.claim_succeeded = True
        elif decision.needs_invite:
            prepared_invite = await self._prepare_invite(msg, rule)
            if prepared_invite is None:
                return False
            invites, amount_cny, days, content = prepared_invite
            quantity = len(invites) or quantity
            card_code = "\n".join(item.token for item in invites)
        elif decision.needs_accounts:
            allocation_token = secrets.token_urlsafe(32)
            decision.account_token = allocation_token
            prepared_accounts = await self._prepare_accounts(
                msg, rule, token=allocation_token
            )
            if prepared_accounts is None:
                return False
            allocation, amount_cny, days, content = prepared_accounts
            account_token = allocation.token
            decision.account_token = allocation.token
            decision.card_code = f"{settings.account_link_base}/a/{allocation.token}"
            decision.days = days
            decision.amount_cny = amount_cny
            quantity = len(allocation.accounts) or quantity
            card_code = decision.card_code

        # 小小怪已在 create 前完成耐久预占并保存卡串；2018K 保持原认领时机。
        claimed = is_xxgkami
        if not claimed:
            # Cancellation may arrive either side of COMMIT. A per-attempt marker distinguishes
            # our own committed claim from another worker's shared `sending` row.
            claim_token = secrets.token_hex(16)
            decision.claim_token = claim_token
            claim_marker = "delivery_claim:" + claim_token
            decision.claim_succeeded = True
            try:
                claimed = await self.db.mark_sending(
                    account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                    buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                    card_id=decision.card_id, content=content, status="sending",
                    amount_cny=amount_cny, duration_days=days, software_id=software_id,
                    card_code=card_code, quantity=quantity, detail=claim_marker,
                )
            except BaseException:
                try:
                    row = await self.db.fetch_one(
                        "SELECT status, detail FROM orders WHERE account_id = ? AND order_id = ?",
                        (self.account_id, msg.order_id),
                    )
                    decision.claim_succeeded = bool(
                        row is not None
                        and str(row["status"] or "") == "sending"
                        and claim_marker in str(row["detail"] or "")
                    )
                except Exception as inspect_exc:
                    decision.claim_succeeded = True
                    decision.claim_outcome_unknown = True
                    logger.error("[%s] 订单认领状态无法核对，保留已锁资源：%s", self.name, inspect_exc)
                if not decision.claim_succeeded and provisioned:
                    await self._revoke_unclaimed_provisioned(
                        msg, decision, provisioner, provisioned
                    )
                raise
            if not claimed:
                decision.claim_succeeded = False
                logger.warning("[%s] 订单 %s 已发出或正在由另一条路径发送，本次跳过",
                               self.name, msg.order_id)
                # 上游卡是在认领之前建的；认领失败必须回滚本次刚创建的资源。
                if provisioned:
                    await self._revoke_unclaimed_provisioned(
                        msg, decision, provisioner, provisioned
                    )
                return False
            decision.claim_succeeded = True

        # 自动确认必须在发送卡密之前完成。ORDER_STATUS_ERROR 说明订单当前
        # 状态不允许确认发货，此时发卡密等于白送；只有确认成功（或订单已经
        # 是已发货状态）才允许把卡密交给买家。
        confirm_note = ""
        if decision.auto_confirm and msg.order_id:
            decision.confirm_attempted = True
            try:
                ok, detail = await self.client.confirm_shipping(msg.order_id)
            except ConfirmOutcomeUnknown:
                decision.confirm_outcome_unknown = True
                raise
            decision.confirm_result_known = True
            already_delivered = "ORDER_ALREADY_DELIVERY" in detail.upper()
            if ok:
                confirm_note = "确认发货成功：" + detail
                decision.confirm_succeeded = True
            elif already_delivered:
                confirm_note = "订单已发货：" + detail
                decision.confirm_succeeded = True
            else:
                confirm_note = "确认发货失败：" + detail
            logger.info("[%s] 订单 %s %s", self.name, msg.order_id, confirm_note)
            if not ok and not already_delivered:
                failure_detail = confirm_note
                cleanup_failed = False
                cleanup_notes = await self._revoke_unclaimed_provisioned(
                    msg, decision, provisioner, provisioned
                )
                if cleanup_notes:
                    failure_detail += "；" + "；".join(cleanup_notes)
                cleanup_failed = cleanup_failed or bool(cleanup_notes)
                for item in invites:
                    failure_detail += "；MiniDaily 链接：" + item.url
                account_note, account_cleanup_failed = await self._release_account_token(
                    decision, account_token
                )
                failure_detail += account_note
                cleanup_failed = cleanup_failed or account_cleanup_failed
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                    buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                    card_id=decision.card_id, content=content,
                    status=(
                        "xxgkami_manual" if is_xxgkami
                        else "resource_cleanup_failed" if cleanup_failed
                        else "confirm_failed"
                    ),
                    detail=failure_detail, amount_cny=amount_cny, duration_days=days,
                    software_id=software_id, card_code=card_code, quantity=quantity,
                    claim_token=(
                        getattr(decision, "claim_token", None)
                        if cleanup_failed and not is_xxgkami else None
                    ),
                )
                logger.warning("[%s] 订单 %s 确认发货失败，未发送卡密：%s",
                               self.name, msg.order_id, failure_detail)
                return False
        try:
            decision.send_attempted = True
            await self.client.send_text_safe(msg.chat_id, msg.sender_id, content)
            decision.send_result_known = True
        except SendOutcomeUnknown as exc:
            logger.error("[%s] 发货消息发送结果未知：%s", self.name, exc)
            decision.send_outcome_unknown = True
            decision.account_token = None
            detail = "发送结果未知，禁止自动重试；" + str(exc)
            for item in provisioned:
                detail += "；已创建卡密：" + item.card_code
            for item in invites:
                detail += "；MiniDaily 链接：" + item.url
            if account_token:
                detail += "；账号池链接保留：" + str(card_code)
            try:
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                    buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                    card_id=decision.card_id, content=content,
                    status="xxgkami_unknown" if is_xxgkami else "send_unknown", detail=detail,
                    amount_cny=amount_cny, duration_days=days, software_id=software_id,
                    card_code=card_code, quantity=quantity,
                )
            except Exception as record_exc:
                logger.error("[%s] 发送未知状态落盘失败：%s", self.name, record_exc)
                if is_xxgkami:
                    await self._mark_xxgkami_interrupted(msg)
                else:
                    await self._mark_send_unknown(msg, decision)
            return False
        except XianyuError as exc:
            logger.error("[%s] 发货消息发送失败：%s", self.name, exc)
            decision.send_result_known = True
            if decision.confirm_succeeded:
                decision.account_token = None
                detail = "确认发货已成功，但消息明确未发送；资源保留，禁止自动重试，需人工处理/补发核对；" + str(exc)
                for item in provisioned:
                    detail += "；已创建卡密：" + item.card_code
                for item in invites:
                    detail += "；MiniDaily 链接：" + item.url
                if account_token:
                    detail += "；账号池链接保留：" + str(card_code)
                await self.db.record_order(
                    account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                    buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                    card_id=decision.card_id, content=content,
                    status="xxgkami_unknown" if is_xxgkami else "confirmed_send_failed",
                    detail=detail, amount_cny=amount_cny, duration_days=days,
                    software_id=software_id, card_code=card_code, quantity=quantity,
                )
                return False
            detail = ("小小怪发送结果未知，禁止自动重试；" if is_xxgkami else "") + str(exc)
            cleanup_failed = False
            cleanup_notes = await self._revoke_unclaimed_provisioned(
                msg, decision, provisioner, provisioned
            )
            detail += "；" + "；".join(cleanup_notes)
            cleanup_failed = bool(cleanup_notes)
            for item in invites:
                detail += "；MiniDaily 链接：" + item.url
            account_note, account_cleanup_failed = await self._release_account_token(
                decision, account_token
            )
            detail += account_note
            cleanup_failed = cleanup_failed or account_cleanup_failed
            await self.db.record_order(
                account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                card_id=None, content=content,
                status=(
                    "xxgkami_unknown" if is_xxgkami
                    else "resource_cleanup_failed" if cleanup_failed
                    else "send_failed"
                ),
                amount_cny=amount_cny, duration_days=days, software_id=software_id,
                card_code=card_code, quantity=quantity,
                claim_token=(
                    getattr(decision, "claim_token", None)
                    if cleanup_failed and not is_xxgkami else None
                ),
            )
            return False

        decision.message_sent = True
        # 消息已经真实发出：链接必须留在池外，后面即使写库/记日志抛异常，
        # 也不能让 _release_leased_card 把买家已拿到的账号收回。
        decision.account_token = None
        record_detail = confirm_note
        if is_xxgkami:
            # 固定 provider 前缀同时保护最终记录，避免迟到的旧决策将它降级。
            record_detail = "小小怪卡密；本地对账标签：" + build_card_label(
                msg.sender_name or "买家", msg.order_id
            )
            if confirm_note:
                record_detail += "；" + confirm_note
        if account_token:
            record_detail = (
                "账号池链接：" + str(card_code) + "；" + str(quantity)
                + " 个账号；" + str(days) + " 天后自动删除"
            )
            if confirm_note:
                record_detail += "；" + confirm_note
        if invites:
            if str(rule.get("link_type") or "invite") == "gift":
                star_now = int(invites[0].star if invites else 0)
                record_detail = "MiniDaily 专属链接（吧唧赠送）：" + "；".join(
                    item.url for item in invites
                ) + "（" + ("不限星级" if star_now == 0 else str(star_now) + "★") + "，24 小时内有效）"
            else:
                record_detail = "MiniDaily 专属链接（账号入池）：" + "；".join(
                    item.url for item in invites
                ) + "（" + str(days) + " 天/张，30 分钟内有效）"
            if confirm_note:
                record_detail += "；" + confirm_note
        await self.db.record_order(
            account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
            buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
            card_id=decision.card_id, content=content, status="delivered",
            detail=record_detail, amount_cny=amount_cny, duration_days=days,
            software_id=software_id, card_code=card_code, quantity=quantity,
        )
        self.engine.mark_delivered(self.account_id, msg.order_id)
        await self.db.log_message(
            account_id=self.account_id, chat_id=msg.chat_id, sender_id=msg.sender_id,
            sender_name=msg.sender_name, item_id=msg.item_id, order_id=msg.order_id,
            content=content, kind="outgoing",
        )
        if invites:
            logger.info("[%s] 已向 %s 发送 %s 个 MiniDaily 入池链接（规则：%s，%s 天/张）",
                        self.name, msg.sender_name, len(invites), rule.get("name"), days)
        elif account_token:
            logger.info("[%s] 已向 %s 发送账号池链接（规则：%s，%s 个账号，%s 天有效）",
                        self.name, msg.sender_name, rule.get("name"), quantity, days)
        else:
            logger.info("[%s] 已向 %s 发货（规则：%s，%s 元 → %s 天/张 × %s 张，卡密 %s）",
                        self.name, msg.sender_name, rule.get("name"), amount_cny,
                        days, quantity, card_code)
        return True

    async def _resolve_gift_star(
        self, msg: IncomingMessage, rule: dict[str, Any]
    ) -> tuple[int, float | None] | None:
        """算出吧唧赠送星级：固定用规则里的 star，多规格优先按已购规格匹配。"""
        duration_mode = str(rule.get("duration_mode") or "fixed")
        if duration_mode != "tiers":
            star = int(rule.get("star") or 0)
            if star < 0 or star > 5:
                await self._record_failure(
                    msg, rule, "吧唧星级只能是 0~5（0 = 不限）", status="invite_failed",
                )
                return None
            return star, None

        tiers = parse_price_tiers(rule.get("price_tiers"))
        if not tiers:
            await self._record_failure(
                msg, rule, "吧唧赠送规则没有配置规格档位", status="invite_failed",
            )
            return None

        quantity = max(1, int(msg.quantity or 1))
        amount_cny: float | None = msg.amount_cny_hint
        # 轮询已带原始订单；金额提示不能代替买家实际选择的规格。
        raw = msg.raw if isinstance(msg.raw, dict) else {}
        raw_common = raw.get("commonData")
        order = raw if isinstance(raw_common, dict) and raw_common.get("orderId") else None
        if order is None:
            order = await self._find_order_cached(msg.order_id) if msg.order_id else None
        if amount_cny is None:
            if order is None:
                logger.warning("[%s] 吧唧赠送规则查不到订单 %s 金额，%s 秒后重试一次",
                               self.name, msg.order_id, PROVISION_RETRY_DELAY)
                await asyncio.sleep(PROVISION_RETRY_DELAY)
                order = await self._find_order_cached(msg.order_id, fresh=True) if msg.order_id else None
            await self._name_from_order(msg, order)
            if order is None:
                await self._record_failure(
                    msg, rule, "吧唧赠送规则查不到订单金额", status="invite_failed"
                )
                return None
            try:
                amount_cny = pick_amount(order, settings.order_amount_unit).cny
            except AmountError as exc:
                await self._record_failure(
                    msg, rule, "吧唧赠送规则金额解析失败：" + str(exc), status="invite_failed"
                )
                return None

        if settings.max_order_cny > 0 and amount_cny > settings.max_order_cny:
            await self._record_failure(
                msg, rule, "订单金额超上限", amount_cny=amount_cny, status="invite_failed"
            )
            return None
        if quantity > settings.max_order_quantity:
            await self._record_failure(
                msg, rule, f"订单数量 {quantity} 超过上限 {settings.max_order_quantity}",
                amount_cny=amount_cny, status="invite_failed",
            )
            return None

        common = order.get("commonData") if isinstance(order, dict) else None
        selected_id = str(common.get("orderId") or "") if isinstance(common, dict) else ""
        if order is not None and (not selected_id or selected_id != str(msg.order_id or "")):
            await self._record_failure(
                msg, rule, "查单返回的订单号不一致或缺失，停止吧唧发货",
                amount_cny=amount_cny, status="invite_failed",
            )
            return None

        unit_amount = amount_cny / quantity
        tier = _pick_gift_tier(tiers, order, unit_amount)
        if tier is None:
            await self._record_failure(
                msg, rule, "无法唯一确定吧唧规格：请核对订单 SKU/规格与规则档位（单件 ¥" + str(unit_amount) + "）",
                amount_cny=amount_cny, status="invite_failed",
            )
            return None
        return int(tier.get("star") or 0), amount_cny
    async def _resolve_invite_terms(
        self, msg: IncomingMessage, rule: dict[str, Any]
    ) -> tuple[float | None, int] | None:
        """算出二维码挂载天数；支持固定、按金额、按商品规格。"""
        duration_mode = str(rule.get("duration_mode") or "fixed")
        fixed_days = int(rule.get("fixed_days") or 0)
        days_per_cny = float(rule.get("days_per_cny") or 1)
        quantity = max(1, int(msg.quantity or 1))
        amount_cny: float | None = msg.amount_cny_hint

        if amount_cny is None and duration_mode != "fixed":
            order = await self._find_order_cached(msg.order_id) if msg.order_id else None
            if order is None:
                logger.warning("[%s] 二维码规则查不到订单 %s 金额，%s 秒后重试一次",
                               self.name, msg.order_id, PROVISION_RETRY_DELAY)
                await asyncio.sleep(PROVISION_RETRY_DELAY)
                order = await self._find_order_cached(msg.order_id, fresh=True) if msg.order_id else None
            await self._name_from_order(msg, order)
            if order is None:
                await self._record_failure(
                    msg, rule, "二维码规则查不到订单金额", status="invite_failed"
                )
                return None
            try:
                amount_cny = pick_amount(order, settings.order_amount_unit).cny
            except AmountError as exc:
                await self._record_failure(
                    msg, rule, "二维码规则金额解析失败：" + str(exc), status="invite_failed"
                )
                return None

        if amount_cny is not None and settings.max_order_cny > 0 and amount_cny > settings.max_order_cny:
            await self._record_failure(
                msg, rule, "订单金额超上限", amount_cny=amount_cny, status="invite_failed"
            )
            return None
        if quantity > settings.max_order_quantity:
            await self._record_failure(
                msg, rule, f"订单数量 {quantity} 超过上限 {settings.max_order_quantity}",
                amount_cny=amount_cny, status="invite_failed",
            )
            return None

        # 按件数购买时，规格/按金额换算都用单件实付，避免总额翻倍
        unit_amount = (amount_cny / quantity) if amount_cny is not None else None

        if duration_mode == "tiers":
            tiers = parse_price_tiers(rule.get("price_tiers"))
            if not tiers:
                await self._record_failure(
                    msg, rule, "二维码规则没有配置规格档位", amount_cny=amount_cny,
                    status="invite_failed",
                )
                return None
            tier = pick_price_tier(tiers, unit_amount or 0.0)
            if tier is None:
                await self._record_failure(
                    msg, rule, "没有匹配的规格档位（单件 ¥" + str(unit_amount) + "）",
                    amount_cny=amount_cny, status="invite_failed",
                )
                return None
            days = int(tier["days"])
        elif duration_mode == "fixed":
            days = fixed_days
            if days < 0:
                await self._record_failure(
                    msg, rule, "二维码挂载天数为负数", duration_days=days,
                    status="invite_failed",
                )
                return None
        else:
            days = days_from_amount(unit_amount or 0.0, days_per_cny)
            if days <= 0:
                await self._record_failure(
                    msg, rule, "二维码换算出 0 天", amount_cny=amount_cny,
                    status="invite_failed",
                )
                return None
        return amount_cny, days

    async def _prepare_invite(
        self, msg: IncomingMessage, rule: dict[str, Any]
    ) -> tuple[list[MiniDailyInvite], float | None, int, str] | None:
        """按购买件数生成 MiniDaily 专属链接（账号入池 / 吧唧赠送）并渲染文案。"""
        link_type = str(rule.get("link_type") or "invite")
        quantity = max(1, int(msg.quantity or 1))
        label = build_card_label(msg.sender_name or "买家", msg.order_id)
        amount_cny: float | None = None
        days = 0
        star = 0
        if link_type == "gift":
            gift_terms = await self._resolve_gift_star(msg, rule)
            if gift_terms is None:
                return None
            star, amount_cny = gift_terms
        else:
            terms = await self._resolve_invite_terms(msg, rule)
            if terms is None:
                return None
            amount_cny, days = terms
        invites: list[MiniDailyInvite] = []
        try:
            for _index in range(quantity):
                if link_type == "gift":
                    invites.append(await MiniDailyClient().create_gift(star, note=label))
                else:
                    invites.append(await MiniDailyClient().create_invite(days, note=label))
        except MiniDailyError as exc:
            logger.error("[%s] MiniDaily 专属链接生成失败（已建 %s/%s 个）：%s",
                         self.name, len(invites), quantity, exc)
            await self._record_failure(
                msg, rule, "MiniDaily 专属链接生成失败：" + str(exc),
                duration_days=days, status="invite_failed",
            )
            return None

        urls = "\n".join(item.url for item in invites)
        content = render(
            rule["content"],
            buyer_name=msg.sender_name,
            item_id=msg.item_id,
            order_id=msg.order_id,
            card=urls,
            qr_url=urls,
            days=days,
            quantity=quantity,
            star=star,
        )
        if not content.strip():
            if link_type == "gift":
                content = (
                    "你好 {buyer}，这是你的 MiniDaily 吧唧赠送链接：\n\n"
                    "{qr_url}\n\n星级：{star}\n"
                    "链接 24 小时内有效，请尽快打开并按页面提示填写迷你号、选择吧唧。"
                )
            else:
                content = (
                    "你好 {buyer}，这是你的 MiniDaily 账号入池链接：\n\n"
                    "{qr_url}\n\n挂载天数：{days} 天\n"
                    "链接 30 分钟内有效，请尽快打开并按页面提示填写迷你号/密码。"
                )
            content = render(
                content, buyer_name=msg.sender_name, order_id=msg.order_id,
                qr_url=urls, days=days, quantity=quantity, star=star,
            )
        return invites, amount_cny, days, content

    async def _prepare_accounts(
        self, msg: IncomingMessage, rule: dict[str, Any], *, token: str | None = None
    ) -> tuple[Any, float | None, int, str] | None:
        """账号池模式：按件数原子锁定账号，生成一个专属链接并渲染文案。"""
        if not msg.order_id:
            logger.error("[%s] 账号池模式需要订单号，但这条消息里没有", self.name)
            await self._record_failure(msg, rule, "缺少订单号", status="account_failed")
            return None

        quantity = max(1, int(msg.quantity or 1))
        buy_num = quantity
        amount_cny = msg.amount_cny_hint
        order = await self._find_order_cached(msg.order_id)
        if order is not None:
            await self._name_from_order(msg, order)
            buy_num = max(1, _quantity_from_order(order))
            quantity = max(quantity, buy_num)
            msg.quantity = quantity
            if amount_cny is None:
                try:
                    amount_cny = pick_amount(order, settings.order_amount_unit).cny
                except AmountError:
                    pass
        else:
            # 订单缓存里没有也不阻断：订单轮询/IM 推送已经验证过订单，
            # 这里只是尽量把件数和金额补准。
            logger.warning("[%s] 账号池模式查不到订单 %s 缓存，按消息里的件数 %s 处理",
                           self.name, msg.order_id, quantity)

        # 账号池规则按商品规格配置「每件发多少个账号」；没配置规格时沿用订单件数。
        tiers = parse_price_tiers(rule.get("price_tiers"))
        if tiers:
            tier = _pick_tier_for_order(tiers, order, amount_cny)
            per_unit = _tier_accounts(tier)
            if per_unit > 0:
                quantity = per_unit * buy_num
                msg.quantity = quantity
                logger.info(
                    "[%s] 账号池规格 %s：每件 %s 个 × %s 件 = %s 个账号",
                    self.name, (tier or {}).get("label") or "未命名", per_unit, buy_num, quantity,
                )
            else:
                logger.warning(
                    "[%s] 账号池规则 %s 未匹配到带账号数的规格（订单规格=%r，金额=%s），按订单件数 %s 处理",
                    self.name, rule.get("name") or rule.get("item_id"), _order_spec_label(order),
                    amount_cny, quantity,
                )

        account_limit = max(1, int(settings.account_max_quantity))
        if quantity > account_limit:
            await self._record_failure(
                msg, rule, f"账号数量 {quantity} 超过上限 {account_limit}",
                amount_cny=amount_cny, status="account_failed",
            )
            return None

        item_id = msg.item_id or str(rule.get("item_id") or "*")
        token = token or secrets.token_urlsafe(32)
        try:
            allocation = await self.db.allocate_accounts(
                item_id=item_id,
                order_id=msg.order_id,
                buyer_id=msg.sender_id,
                count=quantity,
                ttl_days=settings.account_link_ttl_days,
                token=token,
            )
        except Exception as exc:
            logger.exception("[%s] 账号池分配失败：%s", self.name, exc)
            await self._record_failure(
                msg, rule, "账号池分配失败：" + str(exc),
                amount_cny=amount_cny, status="account_failed",
            )
            return None
        if allocation is None:
            logger.error("[%s] 账号池库存不足（商品 %s，需要 %s 个）",
                         self.name, item_id, quantity)
            await self._record_failure(
                msg, rule, f"账号池库存不足（需要 {quantity} 个）",
                amount_cny=amount_cny, status="account_failed",
            )
            return None

        days = max(1, int(settings.account_link_ttl_days))
        link = f"{settings.account_link_base}/a/{allocation.token}"
        try:
            content = render(
                rule["content"],
                buyer_name=msg.sender_name,
                item_id=msg.item_id,
                order_id=msg.order_id,
                card=link,
                link=link,
                amount_cny=amount_cny,
                days=days,
                quantity=quantity,
            )
            if not content.strip():
                content = (
                    "你好 {buyer}，这是你的专属账号链接：\n\n{link}\n\n"
                    "共 {quantity} 个账号，链接 {days} 天内有效。"
                    "打开后可逐个查看账号、密码、注册时间，也可下载原始 JSON。"
                )
                content = render(
                    content,
                    buyer_name=msg.sender_name,
                    item_id=msg.item_id,
                    order_id=msg.order_id,
                    card=link,
                    link=link,
                    amount_cny=amount_cny,
                    days=days,
                    quantity=quantity,
                )
        except Exception as exc:
            logger.exception("[%s] 账号池文案渲染失败：%s", self.name, exc)
            await self.db.release_account_link(allocation.token)
            await self._record_failure(
                msg, rule, "账号池文案渲染失败：" + str(exc),
                amount_cny=amount_cny, duration_days=days, status="account_failed",
            )
            return None
        if not content.strip():
            await self.db.release_account_link(allocation.token)
            await self._record_failure(
                msg, rule, "发货内容为空", amount_cny=amount_cny,
                duration_days=days, status="account_failed",
            )
            return None
        return allocation, amount_cny, days, content

    async def _provision_card_with_retry(
        self, software_id: str, days: int, label: str, *, username: str,
        provisioner: Provisioner | None = None,
    ) -> Provisioned:
        """确定性建卡失败后最多重试一次，间隔 10 秒。

        配置错误和结果不明的请求不重试，避免重复建卡。
        """
        provisioner = provisioner if provisioner is not None else self.provisioner
        assert provisioner is not None
        try:
            return await provisioner.provision(
                software_id, days, label, username=username
            )
        except UpstreamOutcomeUnknown:
            raise
        except UpstreamError as exc:
            text = str(exc)
            if any(marker in text for marker in (
                "未配置", "不在 XY_2018K_INSTANCES", "天数不能", "实例不存在",
            )):
                raise
            logger.warning("[%s] 2018K 建卡失败，%s 秒后重试一次：%s",
                           self.name, PROVISION_RETRY_DELAY, exc)
            await asyncio.sleep(PROVISION_RETRY_DELAY)
            return await provisioner.provision(
                software_id, days, label, username=username
            )

    async def _provision(
        self, msg: IncomingMessage, rule: dict[str, Any], *,
        provisioner: Provisioner | XXGKamiProvisioner | None = None,
    ) -> tuple[list[Provisioned], float | None, int, str] | None:
        """按共同规则解析金额/天数，交给本单捕获的 provider 创建卡密。"""
        is_xxgkami = rule.get("mode") == "xxgkami"
        provider_name = "小小怪" if is_xxgkami else "2018K"
        if provisioner is None:
            provisioner = self.xxgkami_provisioner if is_xxgkami else self.provisioner
        if provisioner is None:
            logger.error("[%s] 规则是 %s 模式，但没有配置实例/密钥", self.name, provider_name)
            await self._record_failure(msg, rule, provider_name + " 未配置")
            return None
        if not msg.order_id:
            logger.error("[%s] %s 模式需要订单号，但这条消息里没有", self.name, provider_name)
            await self._record_failure(msg, rule, "缺少订单号")
            return None

        assert self.client is not None
        software_id = str(rule.get("software_id") or "").strip()
        if not software_id:
            logger.error("[%s] 规则「%s」没有选择 %s 实例", self.name, rule.get("name"), provider_name)
            await self._record_failure(msg, rule, "规则未选择 " + provider_name + " 实例")
            return None

        duration_mode = str(rule.get("duration_mode") or "fixed")
        fixed_days = int(rule.get("fixed_days") or 0)
        days_per_cny = float(rule.get("days_per_cny") or 1)
        quantity = max(1, int(msg.quantity or 1))

        # 订单轮询那条路已经带了实付金额，直接用，省掉一次订单详情往返
        amount_cny: float | None = msg.amount_cny_hint

        # 即使固定天数，也尽量把订单金额和买家真名查到：金额进发货记录，名字进卡密备注
        if amount_cny is None:
            order = await self._find_order_cached(msg.order_id)
            if order is None and duration_mode != "fixed":
                logger.warning("[%s] 查不到订单 %s 金额，%s 秒后重试一次",
                               self.name, msg.order_id, PROVISION_RETRY_DELAY)
                await asyncio.sleep(PROVISION_RETRY_DELAY)
                order = await self._find_order_cached(msg.order_id, fresh=True)
            await self._name_from_order(msg, order)
            if order is not None:
                quantity = max(quantity, _quantity_from_order(order))
                msg.quantity = quantity
            if order is None:
                if duration_mode == "fixed":
                    logger.warning(
                        "[%s] 查不到订单 %s 金额，改用规则固定天数 %s 天",
                        self.name, msg.order_id, fixed_days,
                    )
                else:
                    logger.error("[%s] 重试后仍查不到订单 %s 的金额", self.name, msg.order_id)
                    await self._record_failure(msg, rule, "查不到订单金额")
                    return None
            else:
                try:
                    amount_cny = pick_amount(order, settings.order_amount_unit).cny
                except AmountError as exc:
                    if duration_mode == "fixed":
                        logger.warning(
                            "[%s] 订单 %s 金额解析失败（%s），改用规则固定天数 %s 天",
                            self.name, msg.order_id, exc, fixed_days,
                        )
                    else:
                        logger.error("[%s] 订单 %s 金额解析失败：%s", self.name, msg.order_id, exc)
                        await self._record_failure(msg, rule, "金额解析失败")
                        return None

        if amount_cny is not None and settings.max_order_cny > 0 and amount_cny > settings.max_order_cny:
            logger.error("[%s] 订单 %s 金额 %s 元超过上限 %s 元，拒绝自动发货",
                         self.name, msg.order_id, amount_cny, settings.max_order_cny)
            await self._record_failure(msg, rule, "订单金额超上限", amount_cny=amount_cny)
            return None

        if quantity > max(1, int(settings.max_order_quantity)):
            logger.error("[%s] 订单 %s 购买 %s 件，超过上限 %s 件",
                         self.name, msg.order_id, quantity, settings.max_order_quantity)
            await self._record_failure(
                msg, rule, f"订单数量 {quantity} 超过上限 {settings.max_order_quantity}",
                amount_cny=amount_cny, software_id=software_id,
            )
            return None

        # 按金额换算/规格匹配时，用「单件实付」而不是订单总额：
        # 买 2 件时总额是 2 倍，拿总额算会让每张卡都翻倍。
        unit_amount = (amount_cny / quantity) if amount_cny is not None else None

        if duration_mode == "tiers":
            tiers = parse_price_tiers(rule.get("price_tiers"))
            if not tiers:
                logger.error("[%s] 规则「%s」按规格发货，但没有配置任何规格档位",
                             self.name, rule.get("name"))
                await self._record_failure(msg, rule, "规则没有配置规格档位", amount_cny=amount_cny)
                return None
            tier = pick_price_tier(tiers, unit_amount or 0.0)
            if tier is None:
                logger.error("[%s] 订单 %s 单件金额 %s 元没有匹配的规格档位",
                             self.name, msg.order_id, unit_amount)
                await self._record_failure(
                    msg, rule, "没有匹配的规格档位（订单 ¥" + str(amount_cny) + "）",
                    amount_cny=amount_cny, software_id=software_id,
                )
                return None
            days = int(tier["days"])
            logger.info("[%s] 按规格「%s」¥%s → %s 天", self.name,
                        tier.get("label"), tier.get("price"), days)
        elif duration_mode == "fixed":
            days = fixed_days
            if days < 0:
                logger.error("[%s] 规则「%s」固定天数为负数", self.name, rule.get("name"))
                await self._record_failure(msg, rule, "固定天数为负数", amount_cny=amount_cny)
                return None
        else:
            days = days_from_amount(unit_amount or 0.0, days_per_cny)
            if days <= 0:
                logger.error("[%s] 订单 %s 换算天数为 0（单件金额 %s，每元 %s 天）",
                             self.name, msg.order_id, unit_amount, days_per_cny)
                await self._record_failure(msg, rule, "换算天数为 0", amount_cny=amount_cny)
                return None

        if is_xxgkami and not 0 <= days <= 365:
            await self._record_failure(
                msg, rule, "小小怪天数必须为 0（永久）或 1..365",
                amount_cny=amount_cny, duration_days=days, software_id=software_id,
            )
            return None

        label = build_card_label(msg.sender_name or "买家", msg.order_id)
        if is_xxgkami:
            return await self._provision_xxgkami_once(
                msg, rule, provisioner, software_id, days, label, amount_cny, quantity
            )
        provisioned: list[Provisioned] = []
        try:
            for _index in range(quantity):
                provisioned.append(await self._provision_card_with_retry(
                    software_id, days, label, username=msg.sender_name or "买家",
                    provisioner=provisioner,
                ))
        except UpstreamOutcomeUnknown as exc:
            logger.error("[%s] 2018K 建卡结果未知（已建 %s/%s 张）：%s",
                         self.name, len(provisioned), quantity, exc)
            cleanup_notes = await self._revoke_unclaimed_provisioned(
                msg, None, provisioner, provisioned
            )
            detail = "2018K 建卡结果未知，禁止自动重试：" + str(exc)
            if provisioned:
                detail += "；本次已知卡密：" + ", ".join(
                    item.card_code for item in provisioned
                )
            if cleanup_notes:
                detail += "；已知卡密回滚需人工处理：" + "；".join(cleanup_notes)
            await self._record_failure(
                msg, rule, detail, amount_cny=amount_cny, duration_days=days,
                software_id=software_id, status="upstream_unknown",
            )
            return None
        except asyncio.CancelledError:
            logger.error("[%s] 2018K 建卡流程被取消（已建 %s/%s 张），禁止自动重试",
                         self.name, len(provisioned), quantity)
            await self._revoke_unclaimed_provisioned(
                msg, None, provisioner, provisioned
            )
            await self._record_failure(
                msg, rule,
                "2018K 建卡流程被取消，结果可能未知；禁止自动重试，请人工核对",
                amount_cny=amount_cny, duration_days=days,
                software_id=software_id, status="upstream_unknown",
            )
            raise
        except UpstreamError as exc:
            logger.error("[%s] 2018K 建卡密失败（已建 %s/%s 张）：%s",
                         self.name, len(provisioned), quantity, exc)
            cleanup_notes = await self._revoke_unclaimed_provisioned(
                msg, None, provisioner, provisioned
            )
            detail = "2018K 建卡密失败：" + str(exc)
            if cleanup_notes:
                detail += "；回滚需人工处理：" + "；".join(cleanup_notes)
            await self._record_failure(
                msg, rule, detail,
                amount_cny=amount_cny, duration_days=days, software_id=software_id,
            )
            return None

        content = render(
            rule["content"],
            buyer_name=msg.sender_name,
            item_id=msg.item_id,
            order_id=msg.order_id,
            card="\n".join(item.card_code for item in provisioned),
            amount_cny=amount_cny,
            days=days,
            quantity=quantity,
        )
        return provisioned, amount_cny, days, content

    async def _provision_xxgkami_once(
        self, msg: IncomingMessage, rule: dict[str, Any], provisioner: XXGKamiProvisioner,
        software_id: str, days: int, label: str, amount_cny: float | None, quantity: int,
    ) -> tuple[list[Provisioned], float | None, int, str] | None:
        """耐久预占先于 create；每张结果先落盘，不自动重试非幂等请求。"""
        claimed = await self.db.mark_sending(
            claim_status="xxgkami_provisioning",
            account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
            buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
            card_id=None, card_code="", content="", amount_cny=amount_cny,
            duration_days=days, software_id=software_id, quantity=quantity,
            detail="小小怪建卡预占；本地对账标签：" + label
            + "；中断后建卡结果未知，禁止自动重试，请人工核对",
        )
        if not claimed:
            logger.warning("[%s] 订单 %s 已预占或已发出，小小怪不重复建卡", self.name, msg.order_id)
            return None

        provisioned: list[Provisioned] = []
        content = ""

        async def save(status: str, detail: str) -> None:
            await self.db.record_order(
                account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
                buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
                card_id=None, card_code="\n".join(item.card_code for item in provisioned),
                content=content, amount_cny=amount_cny, duration_days=days,
                software_id=software_id, quantity=quantity, status=status,
                detail=detail + "；本地对账标签：" + label,
            )

        try:
            for _index in range(quantity):
                # 这里只请求一次。超时/坏响应必须人工核对，不能重放 create。
                item = await provisioner.provision(
                    software_id, days, label, username=msg.sender_name or "买家"
                )
                provisioned.append(item)
                await save(
                    "xxgkami_provisioning",
                    f"小小怪已建 {len(provisioned)}/{quantity} 张；卡串已保存；"
                    "流程中断后建卡/发送结果未知，禁止自动重试，请人工核对",
                )
            content = render(
                rule["content"], buyer_name=msg.sender_name, item_id=msg.item_id,
                order_id=msg.order_id, card="\n".join(item.card_code for item in provisioned),
                amount_cny=amount_cny, days=days, quantity=quantity,
            )
            if not content.strip():
                raise UpstreamError("发货内容为空")
            await save(
                "xxgkami_provisioning",
                "小小怪卡密及文案已保存；中断后发送结果未知，禁止自动重试，请人工核对",
            )
        except BaseException as exc:
            unknown = isinstance(exc, XXGKamiOutcomeUnknown) or not isinstance(exc, UpstreamError)
            detail = ("小小怪建卡/记录结果未知：" if unknown else "小小怪建卡失败：") + str(exc)
            detail += f"；已知卡密 {len(provisioned)}/{quantity} 张；禁止自动重试，待人工核对处理"
            # 公开接口不支持删卡；已知卡串必须留在订单里供人工对账/补发。
            try:
                await save("xxgkami_unknown" if unknown else "xxgkami_manual", detail)
            except Exception as save_exc:
                logger.error(
                    "[%s] 小小怪结果落盘失败，保留原预占；已知卡密 %s；%s",
                    self.name, "\n".join(item.card_code for item in provisioned), save_exc,
                )
            if not isinstance(exc, Exception):
                raise
            logger.error("[%s] 订单 %s %s", self.name, msg.order_id, detail)
            return None
        return provisioned, amount_cny, days, content

    async def _record_blocked(self, msg: IncomingMessage, reason: str) -> None:
        """记一条「有人拿『我已付款』想触发发货，但没过鉴权」。

        没有订单号时不落库（否则买家刷屏就能把表写满），只留日志；
        有订单号则落一条 blocked，方便事后对照是不是有人在试别人的单。
        """
        logger.warning("[%s] 拦截可疑发货请求（买家 %s，订单 %s）：%s —— %s",
                       self.name, msg.sender_id, msg.order_id or "-", _preview(msg.content), reason)
        if not msg.order_id:
            return
        await self.db.record_order(
            account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
            buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=None,
            card_id=None, content="", status="blocked", detail=reason,
            quantity=max(1, int(msg.quantity or 1)),
        )

    async def _record_failure(
        self,
        msg: IncomingMessage,
        rule: dict[str, Any],
        reason: str,
        *,
        amount_cny: float | None = None,
        duration_days: int | None = None,
        software_id: str | None = None,
        status: str = "upstream_failed",
    ) -> None:
        """记一条失败。

        金额要尽量带上：页面上的「—」看不出这单值多少钱，
        事后排查「是不是金额算错了才失败」就得多翻一遍日志。
        失败发生得早（金额还没解析出来）时才留空。
        """
        await self.db.record_order(
            account_id=self.account_id, order_id=msg.order_id, item_id=msg.item_id,
            buyer_id=msg.sender_id, buyer_name=msg.sender_name, rule_id=rule.get("id"),
            card_id=None, content="", status=status, detail=reason,
            amount_cny=amount_cny, duration_days=duration_days, software_id=software_id,
            quantity=max(1, int(msg.quantity or 1)),
        )

class WorkerManager:
    """管理所有账号的 Worker 生命周期。"""

    def __init__(self, db: Database, provisioner: Provisioner | None = None,
                 xxgkami_provisioner: XXGKamiProvisioner | None = None) -> None:
        self.db = db
        self.engine = DeliveryEngine(db, cooldown=settings.delivery_cooldown)
        self.reply_engine = AutoReplyEngine(db)
        #: 上游联动（2018K）。没配置就是 None，规则选了 2018K 模式会明确报错。
        self.provisioner = provisioner if provisioner is not None else (Provisioner() if k2018_ready() else None)
        self.xxgkami_provisioner = (
            xxgkami_provisioner if xxgkami_provisioner is not None
            else (XXGKamiProvisioner() if xxgkami_ready() else None)
        )
        self.workers: dict[int, AccountWorker] = {}
        #: 后台一次性任务（上游预热等），留引用防止被 GC
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    async def sync(self) -> None:
        """让运行中的 Worker 与数据库账号表保持一致。"""
        accounts = await self.db.list_accounts()
        wanted = {int(a["id"]): a for a in accounts if a["enabled"] and a["cookie"].strip()}

        for account_id in list(self.workers):
            if account_id not in wanted:
                await self.workers.pop(account_id).stop()

        for account_id, account in wanted.items():
            worker = self.workers.get(account_id)
            if worker is None:
                worker = AccountWorker(self.db, account, self.engine, self.provisioner,
                                       self.reply_engine, self.xxgkami_provisioner)
                self.workers[account_id] = worker
                worker.start()
            else:
                # 扫码重新登录后 Cookie 会变；旧 worker 可能还在用旧 Cookie，
                # 或者已经因为 cookie_expired 退出了。两种情况都要重启，
                # 否则「重新登录成功」但后台一直不重连，看起来就像总是掉登录。
                cookie_changed = worker.account.get("cookie") != account.get("cookie")
                worker.account = account
                if cookie_changed or not worker.is_running:
                    await worker.stop()
                    worker.start()

        # 上游连接（DNS/TLS/登录）提前建好，免得第一单多等一次握手；
        # 即使还没登录闲鱼账号，也要探测 2018K，面板才能显示真实连接状态。
        if self.provisioner is not None:
            warmup = getattr(self.provisioner, "warmup", None)
            if warmup is not None:
                task = asyncio.create_task(warmup(), name="upstream-warmup")
                # 留个引用，否则任务对象可能被 GC，异常也没人收
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

        if self.xxgkami_provisioner is not None and not settings.dry_run:
            task = asyncio.create_task(self.xxgkami_provisioner.warmup(), name="xxgkami-warmup")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def k2018_health(self) -> dict[str, Any]:
        """给后台用的 2018K 最近连接状态；没配置时明确返回未配置。"""
        if self.provisioner is None:
            return {
                "ok": False,
                "error": "2018K 未配置",
                "checked_at": 0.0,
                "instances": [],
                "admin_ok": None,
                "admin_error": "",
            }
        health = getattr(self.provisioner, "health", None)
        if health is None:
            return {"ok": None, "error": "", "checked_at": 0.0, "instances": []}
        return health()

    async def check_k2018_health(self) -> dict[str, Any]:
        """手动触发一次 2018K 连接检测。

        不做定时轮询：每次探测都是一次上游请求，只在启动、保存配置或
        用户点「重新检测」时发，避免长期高频请求触发上游防护。
        """
        provisioner = self.provisioner
        warmup = getattr(provisioner, "warmup", None) if provisioner is not None else None
        if warmup is not None:
            try:
                await warmup(quiet=True, check_admin=False)
            except Exception as exc:  # pragma: no cover - 手动检测失败也要返回最近状态
                logger.warning("2018K 手动检测异常：%s", exc)
        return self.k2018_health()

    async def reload_k2018(self) -> None:
        """面板保存配置后热切换上游，不用重启整个服务。

        先建新连接并做一次 warmup，成功后再把 running worker 指过去；
        旧连接关闭失败只记日志，不能让新配置回滚。
        """
        old = self.provisioner
        new = Provisioner() if k2018_ready() else None
        self.provisioner = new
        for worker in self.workers.values():
            worker.provisioner = new
        if new is not None:
            await new.warmup()
        if old is not None and old is not new:
            close = getattr(old, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception as exc:  # pragma: no cover - 关闭旧连接不影响新配置
                    logger.warning("关闭旧 2018K 连接失败：%s", exc)

    def xxgkami_health(self) -> dict[str, Any]:
        """小小怪最近一次只读检测结果。"""
        if self.xxgkami_provisioner is None:
            return {
                "ok": False, "error": "小小怪卡密未配置", "checked_at": 0.0,
                "instances": [], "admin_ok": None, "admin_error": "",
            }
        return self.xxgkami_provisioner.health()

    async def check_xxgkami_health(self) -> dict[str, Any]:
        provisioner = self.xxgkami_provisioner
        if provisioner is not None:
            try:
                await provisioner.warmup(quiet=True, check_admin=False)
            except Exception as exc:
                logger.warning("小小怪手动检测异常：%s", exc)
        return self.xxgkami_health()

    async def reload_xxgkami(self) -> None:
        """设置变更只切换新发货引用，本单仍绑定原 provider。"""
        old = self.xxgkami_provisioner
        new = XXGKamiProvisioner() if xxgkami_ready() else None
        self.xxgkami_provisioner = new
        for worker in self.workers.values():
            worker.xxgkami_provisioner = new
        if new is not None and not settings.dry_run:
            await new.warmup()
        if old is not None and old is not new:
            try:
                await old.close()
            except Exception as exc:
                logger.warning("关闭旧小小怪连接失败：%s", exc)

    async def stop_all(self) -> None:
        await asyncio.gather(*(w.stop() for w in self.workers.values()), return_exceptions=True)
        self.workers.clear()
        # 上游两个 httpx client 是常驻的，不关就跟着进程泄漏到底
        if self.provisioner is not None:
            close = getattr(self.provisioner, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception as exc:
                    logger.warning("关闭上游连接失败：%s", exc)
        if self.xxgkami_provisioner is not None:
            try:
                await self.xxgkami_provisioner.close()
            except Exception as exc:
                logger.warning("关闭小小怪连接失败：%s", exc)

    def status(self) -> list[dict[str, Any]]:
        return [
            {
                "account_id": wid,
                "name": w.name,
                "status": w.status,
                "last_error": w.last_error,
            }
            for wid, w in self.workers.items()
        ]
