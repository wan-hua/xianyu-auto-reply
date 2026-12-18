"""SQLite 存储层。

故意保持轻量：单文件 SQLite + aiosqlite，部署不需要额外中间件。
所有写操作都是显式的，方便在测试里把 DB 换成临时文件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from .config import settings
from .secrets import CookieVault

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    cookie TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    item_id TEXT NOT NULL DEFAULT '*',
    enabled INTEGER NOT NULL DEFAULT 1,
    mode TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL DEFAULT '',
    auto_confirm INTEGER NOT NULL DEFAULT 0,
    usd_multiplier REAL NOT NULL DEFAULT 1,
    fixed_usd REAL NOT NULL DEFAULT 0,
    -- 2018K 上游：规则绑定实例 + 卡密时长（天）
    software_id TEXT NOT NULL DEFAULT '',
    duration_mode TEXT NOT NULL DEFAULT 'fixed',
    fixed_days INTEGER NOT NULL DEFAULT 0,
    days_per_cny REAL NOT NULL DEFAULT 1,
    -- 多规格商品：JSON [{sku_id,label,price,days}]
    price_tiers TEXT NOT NULL DEFAULT '[]',
    -- MiniDaily 专属链接：invite 账号入池 / gift 吧唧赠送
    link_type TEXT NOT NULL DEFAULT 'invite',
    star INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL DEFAULT '*',
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',
    order_id TEXT,
    buyer_id TEXT,
    sold_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cards_pool ON cards (status, item_id);

-- 账号池：一行一个可售账号；payload 是 CookieVault 加密后的完整 JSON。
-- uin 明文只用于去重和后台展示，密码/token 只存在密文里。
CREATE TABLE IF NOT EXISTS account_pool (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL DEFAULT '*',
    uin TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',
    link_token TEXT,
    order_id TEXT,
    buyer_id TEXT,
    assigned_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_pool_stock ON account_pool (status, item_id);
CREATE INDEX IF NOT EXISTS idx_account_pool_link ON account_pool (link_token);

-- 买家专属链接：token 不可猜，过期后账号行和链接一起物理删除。
CREATE TABLE IF NOT EXISTS account_links (
    token TEXT PRIMARY KEY,
    order_id TEXT,
    item_id TEXT,
    account_count INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_viewed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_account_links_expires ON account_links (expires_at);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    order_id TEXT,
    item_id TEXT,
    buyer_id TEXT,
    buyer_name TEXT,
    rule_id INTEGER,
    card_id INTEGER,
    content TEXT,
    amount_cny REAL,
    quantity INTEGER NOT NULL DEFAULT 1,
    quota_usd REAL,
    api_key_id TEXT,
    card_code TEXT,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_dedup ON orders (account_id, order_id) WHERE order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders (created_at DESC);

CREATE TABLE IF NOT EXISTS reply_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'keyword',
    item_id TEXT NOT NULL DEFAULT '*',
    keywords TEXT NOT NULL DEFAULT '',
    match_type TEXT NOT NULL DEFAULT 'contains',
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    once_per_chat INTEGER NOT NULL DEFAULT 1,
    cooldown INTEGER NOT NULL DEFAULT 60,
    priority INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    msg_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_seen_messages ON seen_messages (account_id, msg_key);

CREATE TABLE IF NOT EXISTS reply_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    sender_id TEXT NOT NULL DEFAULT '',
    chat_key TEXT NOT NULL DEFAULT '',
    rule_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reply_hits_dedup ON reply_hits (account_id, sender_id, chat_key, rule_id);
CREATE INDEX IF NOT EXISTS idx_reply_hits_rule ON reply_hits (account_id, sender_id, rule_id, created_at);

CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    chat_id TEXT,
    sender_id TEXT,
    sender_name TEXT,
    item_id TEXT,
    order_id TEXT,
    content TEXT,
    kind TEXT NOT NULL DEFAULT 'incoming',
    msg_type TEXT NOT NULL DEFAULT 'chat',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages (created_at DESC);

CREATE TABLE IF NOT EXISTS order_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    order_id TEXT NOT NULL,
    action TEXT NOT NULL,
    last_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE (account_id, order_id, action)
);
"""


#: 后加的列：(表, 列, 类型定义)。老库升级时自动补齐，新库建表后也会跑一遍（幂等）。
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("rules", "usd_multiplier", "REAL NOT NULL DEFAULT 1"),
    ("rules", "fixed_usd", "REAL NOT NULL DEFAULT 0"),
    ("rules", "software_id", "TEXT NOT NULL DEFAULT ''"),
    ("rules", "duration_mode", "TEXT NOT NULL DEFAULT 'fixed'"),
    ("rules", "fixed_days", "INTEGER NOT NULL DEFAULT 0"),
    ("rules", "days_per_cny", "REAL NOT NULL DEFAULT 1"),
    ("rules", "price_tiers", "TEXT NOT NULL DEFAULT '[]'"),
    ("orders", "amount_cny", "REAL"),
    ("orders", "quantity", "INTEGER NOT NULL DEFAULT 1"),
    ("orders", "quota_usd", "REAL"),
    ("orders", "api_key_id", "TEXT"),
    ("orders", "card_code", "TEXT"),
    ("orders", "duration_days", "INTEGER"),
    ("orders", "software_id", "TEXT"),
    ("messages", "msg_type", "TEXT NOT NULL DEFAULT 'chat'"),
    ("rules", "link_type", "TEXT NOT NULL DEFAULT 'invite'"),
    ("rules", "star", "INTEGER NOT NULL DEFAULT 0"),
)


def now_iso() -> str:
    """本地时间秒级 ISO 字符串，便于人读。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def _apply_migrations(conn: aiosqlite.Connection) -> None:
    """给已有数据库补上后加的列（SQLite 没有 IF NOT EXISTS 加列语法）。"""
    for table, column, ddl in MIGRATIONS:
        cur = await conn.execute(f"PRAGMA table_info({table})")
        rows = await cur.fetchall()
        existing = {row[1] for row in rows}
        if column in existing:
            continue
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    await conn.commit()


async def _backfill_message_types(conn: aiosqlite.Connection) -> None:
    """给旧消息补「聊天 / 交易通知」分类；只按可识别的内容特征改，不碰订单。"""
    await conn.execute(
        """
        UPDATE messages SET msg_type = 'trade'
        WHERE msg_type = 'chat' AND (
            substr(ltrim(content), 1, 1) = '['
            OR content LIKE '%快给ta一个评价%'
            OR content LIKE '%卖家人不错%'
            OR content LIKE '%买家确认收货%'
            OR content LIKE '%交易成功%'
            OR content LIKE '%去评价%'
            OR content LIKE '%我完成了评价%'
        )
        """
    )
    await conn.commit()


@dataclass(slots=True)
class CardAllocation:
    """一次卡密出库的结果。"""

    card_id: int | None
    content: str | None


@dataclass(slots=True)
class AccountAllocation:
    """一次账号出库的结果：一个链接对应订单里的 N 个账号。"""

    token: str
    item_id: str
    order_id: str
    accounts: list[dict[str, Any]]
    expires_at: str


class Database:
    """极简仓储层。

    每个方法自己开关连接，避免长连接跨事件循环带来的问题；
    SQLite 打开 WAL 后并发读写足够应付几十个账号。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        key_path = settings.cookie_key_path
        if not settings.cookie_key_explicit:
            key_path = self.path.parent / "cookie.key"
        self.cookie_vault = CookieVault(
            key_path, enabled=settings.cookie_encryption
        )

    async def connect(self) -> aiosqlite.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA secure_delete=ON")
        return conn

    async def init(self) -> None:
        conn = await self.connect()
        try:
            await conn.executescript(SCHEMA)
            await conn.commit()
            await _apply_migrations(conn)
            await _backfill_message_types(conn)
            await self._migrate_cookie_encryption(conn)
        finally:
            await conn.close()

    async def _migrate_cookie_encryption(self, conn: aiosqlite.Connection) -> None:
        """把历史明文 Cookie 就地加密；解密失败的数据保留原样并暴露错误。"""
        if not settings.cookie_encryption:
            return
        from .secrets import is_encrypted

        cur = await conn.execute("SELECT id, cookie FROM accounts WHERE cookie != ''")
        rows = await cur.fetchall()
        for row in rows:
            raw = str(row["cookie"] or "")
            if not raw or is_encrypted(raw):
                continue
            try:
                encrypted = self.cookie_vault.encrypt(raw)
            except Exception as exc:  # 密钥不可用时不阻塞启动，但绝不静默写坏
                logger.error("账号 %s Cookie 加密失败：%s", row["id"], exc)
                continue
            await conn.execute(
                "UPDATE accounts SET cookie = ?, updated_at = ? WHERE id = ?",
                (encrypted, now_iso(), row["id"]),
            )
        await conn.commit()

    # ---------------------------------------------------------------- 通用

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        conn = await self.connect()
        try:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
            return [dict(row) for row in rows]
        finally:
            await conn.close()

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        conn = await self.connect()
        try:
            cur = await conn.execute(sql, params)
            await conn.commit()
            return cur.lastrowid or 0
        finally:
            await conn.close()

    # ---------------------------------------------------------------- 配置

    async def get_config(self, key: str) -> str | None:
        """读一条后台配置；没有就返回 None。"""
        row = await self.fetch_one("SELECT value FROM app_config WHERE key = ?", (key,))
        return None if row is None else str(row["value"])

    async def get_all_config(self) -> dict[str, str]:
        rows = await self.fetch_all("SELECT key, value FROM app_config")
        return {str(row["key"]): str(row["value"]) for row in rows}

    async def set_config(self, key: str, value: str) -> None:
        """写一条后台配置（没有就插入）。"""
        conn = await self.connect()
        try:
            await conn.execute(
                "INSERT INTO app_config (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, now_iso()),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def delete_config(self, key: str) -> None:
        await self.execute("DELETE FROM app_config WHERE key = ?", (key,))

    # ---------------------------------------------------------------- 账号

    def _decrypt_account(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        """把账号行里的 Cookie 解密；坏数据返回空 Cookie 并带 cookie_error。"""
        if row is None:
            return None
        raw = str(row.get("cookie") or "")
        if raw.startswith("enc:"):
            plain = self.cookie_vault.decrypt(raw)
            row["cookie"] = plain
            if not plain:
                row["cookie_error"] = self.cookie_vault.last_error or "Cookie 解密失败"
        return row

    async def list_accounts(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM accounts"
        if only_enabled:
            sql += " WHERE enabled = 1"
        rows = await self.fetch_all(sql + " ORDER BY id")
        return [self._decrypt_account(row) or {} for row in rows]

    async def get_account(self, account_id: int) -> dict[str, Any] | None:
        row = await self.fetch_one("SELECT * FROM accounts WHERE id = ?", (account_id,))
        return self._decrypt_account(row)

    async def upsert_account(self, name: str, cookie: str, remark: str = "", enabled: bool = True) -> int:
        ts = now_iso()
        stored = self.cookie_vault.encrypt(cookie) if cookie else ""
        existing = await self.fetch_one("SELECT id FROM accounts WHERE name = ?", (name,))
        if existing:
            await self.execute(
                "UPDATE accounts SET cookie = ?, remark = ?, enabled = ?, updated_at = ? WHERE id = ?",
                (stored, remark, int(enabled), ts, existing["id"]),
            )
            return int(existing["id"])
        return await self.execute(
            "INSERT INTO accounts (name, cookie, remark, enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, stored, remark, int(enabled), ts, ts),
        )

    async def update_account_cookie(self, account_id: int, cookie: str) -> None:
        """把刷新后的 Cookie（含新的 _m_h5_tk）写回数据库。

        不写回的话，进程重启又会拿旧 token 去连，等于每次重启都从头踩一遍
        「令牌过期 → 风控 → Cookie 失效」。
        """
        if not cookie:
            return
        await self.execute(
            "UPDATE accounts SET cookie = ?, updated_at = ? WHERE id = ?",
            (self.cookie_vault.encrypt(cookie), now_iso(), account_id),
        )

    async def delete_account(self, account_id: int) -> None:
        await self.execute("DELETE FROM accounts WHERE id = ?", (account_id,))

    # ---------------------------------------------------------------- 规则

    async def list_rules(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rules"
        if only_enabled:
            sql += " WHERE enabled = 1"
        return await self.fetch_all(sql + " ORDER BY priority DESC, id")

    async def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        return await self.fetch_one("SELECT * FROM rules WHERE id = ?", (rule_id,))

    async def save_rule(self, payload: dict[str, Any], rule_id: int | None = None) -> int:
        """新增或更新发货规则。"""
        ts = now_iso()
        values = (
            payload["name"], payload["item_id"], int(payload["enabled"]), payload["mode"],
            payload["content"], int(payload["auto_confirm"]), int(payload["priority"]),
            payload["remark"], payload.get("software_id") or "",
            payload.get("duration_mode") or "fixed",
            int(payload.get("fixed_days") or 0),
            float(payload.get("days_per_cny") or 1),
            json.dumps(payload.get("price_tiers") or [], ensure_ascii=False),
            payload.get("link_type") or "invite",
            int(payload.get("star") or 0),
        )
        if rule_id:
            await self.execute(
                "UPDATE rules SET name = ?, item_id = ?, enabled = ?, mode = ?, content = ?,"
                " auto_confirm = ?, priority = ?, remark = ?, software_id = ?, duration_mode = ?,"
                " fixed_days = ?, days_per_cny = ?, price_tiers = ?, link_type = ?, star = ?,"
                " updated_at = ? WHERE id = ?",
                (*values, ts, rule_id),
            )
            return rule_id
        return await self.execute(
            "INSERT INTO rules (name, item_id, enabled, mode, content, auto_confirm, priority, remark,"
            " software_id, duration_mode, fixed_days, days_per_cny, price_tiers, link_type, star,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, ts, ts),
        )
    async def delete_rule(self, rule_id: int) -> None:
        await self.execute("DELETE FROM rules WHERE id = ?", (rule_id,))

    # ---------------------------------------------------------- 自动回复

    async def list_reply_rules(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM reply_rules"
        if only_enabled:
            sql += " WHERE enabled = 1"
        return await self.fetch_all(sql + " ORDER BY priority DESC, id")

    async def get_reply_rule(self, rule_id: int) -> dict[str, Any] | None:
        return await self.fetch_one("SELECT * FROM reply_rules WHERE id = ?", (rule_id,))

    async def save_reply_rule(self, payload: dict[str, Any], rule_id: int | None = None) -> int:
        """新增或更新一条自动回复规则（商品 / 关键词两种都走这里）。"""
        ts = now_iso()
        values = (
            payload["name"], payload["kind"], payload.get("item_id") or "*",
            payload.get("keywords") or "", payload.get("match_type") or "contains",
            payload.get("content") or "", int(bool(payload.get("enabled", True))),
            int(bool(payload.get("once_per_chat", True))), int(payload.get("cooldown") or 0),
            int(payload.get("priority") or 0), payload.get("remark") or "",
        )
        if rule_id:
            await self.execute(
                "UPDATE reply_rules SET name = ?, kind = ?, item_id = ?, keywords = ?, match_type = ?,"
                " content = ?, enabled = ?, once_per_chat = ?, cooldown = ?, priority = ?, remark = ?,"
                " updated_at = ? WHERE id = ?",
                (*values, ts, rule_id),
            )
            return rule_id
        return await self.execute(
            "INSERT INTO reply_rules (name, kind, item_id, keywords, match_type, content, enabled,"
            " once_per_chat, cooldown, priority, remark, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, ts, ts),
        )

    async def delete_reply_rule(self, rule_id: int) -> None:
        await self.execute("DELETE FROM reply_rules WHERE id = ?", (rule_id,))

    async def record_reply_hit(self, account_id: int, sender_id: str, chat_key: str,
                               rule_id: int) -> int:
        """记一次「这条规则已经回过这个会话」，用于去重与冷却。"""
        return await self.execute(
            "INSERT INTO reply_hits (account_id, sender_id, chat_key, rule_id, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (account_id, sender_id or "", chat_key or "", rule_id, now_iso()),
        )

    async def reply_hit_exists(self, account_id: int, sender_id: str, chat_key: str,
                              rule_id: int) -> bool:
        """这条规则是否已经在这个会话里回过（once_per_chat 用）。"""
        row = await self.fetch_one(
            "SELECT id FROM reply_hits WHERE account_id = ? AND sender_id = ? AND chat_key = ?"
            " AND rule_id = ? LIMIT 1",
            (account_id, sender_id or "", chat_key or "", rule_id),
        )
        return row is not None

    async def reply_hit_recent(self, account_id: int, sender_id: str, rule_id: int,
                               seconds: int) -> bool:
        """这条规则最近 seconds 秒内是否回过这个买家（冷却用）。"""
        if seconds <= 0:
            return False
        row = await self.fetch_one(
            "SELECT id FROM reply_hits WHERE account_id = ? AND sender_id = ? AND rule_id = ?"
            " AND created_at >= datetime('now', 'localtime', ?) LIMIT 1",
            (account_id, sender_id or "", rule_id, f"-{int(seconds)} seconds"),
        )
        return row is not None

    async def clear_reply_hits(self, rule_id: int | None = None) -> None:
        """清空回复记录：改了规则想立刻重新生效时用。"""
        if rule_id is None:
            await self.execute("DELETE FROM reply_hits")
        else:
            await self.execute("DELETE FROM reply_hits WHERE rule_id = ?", (rule_id,))

    # ---------------------------------------------------------------- 卡密

    async def add_cards(self, contents: Iterable[str], item_id: str = "*") -> int:
        ts = now_iso()
        rows = [(item_id, c.strip(), "available", ts) for c in contents if c and c.strip()]
        if not rows:
            return 0
        conn = await self.connect()
        try:
            await conn.executemany(
                "INSERT INTO cards (item_id, content, status, created_at) VALUES (?, ?, ?, ?)",
                rows,
            )
            await conn.commit()
        finally:
            await conn.close()
        return len(rows)

    async def list_cards(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cards"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return await self.fetch_all(sql, tuple(params))

    async def card_stock(self) -> list[dict[str, Any]]:
        return await self.fetch_all(
            "SELECT item_id, COUNT(*) AS available FROM cards WHERE status = 'available' GROUP BY item_id"
        )

    async def take_card(self, item_id: str, order_id: str | None, buyer_id: str | None) -> CardAllocation:
        """原子地取出一张卡密。

        先匹配该商品专属的卡密，再退化到通配池；取出时立刻标记 sold，
        依靠 UPDATE ... WHERE status = 'available' 保证不会重复发同一张。
        """
        card_id: int | None = None
        sold_at: str | None = None
        commit_started = False
        conn = await self.connect()
        try:
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cur = await conn.execute(
                    "SELECT id, content FROM cards WHERE status = 'available'"
                    " AND (item_id = ? OR item_id = '*')"
                    " ORDER BY CASE WHEN item_id = ? THEN 0 ELSE 1 END, id LIMIT 1",
                    (item_id, item_id),
                )
                row = await cur.fetchone()
                if row is None:
                    await conn.rollback()
                    return CardAllocation(card_id=None, content=None)
                card_id = int(row["id"])
                # Match this lease exactly so delayed cleanup cannot release a later one.
                sold_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
                cur = await conn.execute(
                    "UPDATE cards SET status = 'sold', order_id = ?, buyer_id = ?, sold_at = ?"
                    " WHERE id = ? AND status = 'available'",
                    (order_id, buyer_id, sold_at, card_id),
                )
                if cur.rowcount == 0:
                    await conn.rollback()
                    return CardAllocation(card_id=None, content=None)
                commit_started = True
                await conn.commit()
                return CardAllocation(card_id=card_id, content=str(row["content"]))
            except Exception:
                await conn.rollback()
                raise
            finally:
                await conn.close()
        except asyncio.CancelledError:
            if commit_started and card_id is not None and sold_at is not None:
                try:
                    await self.execute(
                        "UPDATE cards SET status = 'available', order_id = NULL,"
                        " buyer_id = NULL, sold_at = NULL"
                        " WHERE id = ? AND status = 'sold' AND order_id IS ?"
                        " AND buyer_id IS ? AND sold_at = ?",
                        (card_id, order_id, buyer_id, sold_at),
                    )
                except Exception:
                    logger.exception("卡密分配取消后释放卡密 %s 失败", card_id)
            raise

    async def release_card(self, card_id: int) -> None:
        await self.execute(
            "UPDATE cards SET status = 'available', order_id = NULL, buyer_id = NULL, sold_at = NULL"
            " WHERE id = ?",
            (card_id,),
        )

    async def delete_card(self, card_id: int) -> None:
        await self.execute("DELETE FROM cards WHERE id = ?", (card_id,))

    # ---------------------------------------------------------------- 账号池

    def _encrypt_pool_payload(self, account: dict[str, Any]) -> str:
        raw = json.dumps(account, ensure_ascii=False, separators=(",", ":"))
        return self.cookie_vault.encrypt(raw)

    def _decrypt_pool_payload(self, payload: str) -> dict[str, Any]:
        raw = self.cookie_vault.decrypt(payload)
        if not raw:
            raise ValueError(self.cookie_vault.last_error or "账号数据无法解密")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("账号数据不是 JSON 对象")
        return data

    async def add_accounts(
        self, accounts: Iterable[dict[str, Any]], item_id: str = "*"
    ) -> tuple[int, int]:
        """批量入池；返回 (新增数, uin 重复跳过数)。"""
        rows = list(accounts)
        if not rows:
            return 0, 0
        ts = now_iso()
        added = 0
        skipped = 0
        conn = await self.connect()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            for account in rows:
                uin = str(account.get("uin") or "").strip()
                if not uin:
                    continue
                payload = self._encrypt_pool_payload(account)
                cur = await conn.execute(
                    "INSERT OR IGNORE INTO account_pool"
                    " (item_id, uin, payload, status, created_at)"
                    " VALUES (?, ?, ?, 'available', ?)",
                    (item_id or "*", uin, payload, ts),
                )
                if cur.rowcount:
                    added += 1
                else:
                    skipped += 1
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()
        return added, skipped

    async def list_account_pool(
        self, status: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, item_id, uin, status, link_token, order_id, buyer_id,"
            " assigned_at, created_at FROM account_pool"
        )
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return await self.fetch_all(sql, tuple(params))

    async def account_pool_stock(self) -> list[dict[str, Any]]:
        return await self.fetch_all(
            "SELECT item_id, status, COUNT(*) AS count FROM account_pool"
            " GROUP BY item_id, status ORDER BY item_id, status"
        )

    async def delete_available_account(self, account_id: int) -> bool:
        conn = await self.connect()
        try:
            cur = await conn.execute(
                "DELETE FROM account_pool WHERE id = ? AND status = 'available'",
                (account_id,),
            )
            await conn.commit()
            return bool(cur.rowcount)
        finally:
            await conn.close()

    async def allocate_accounts(
        self,
        item_id: str,
        order_id: str,
        buyer_id: str | None,
        count: int,
        ttl_days: int,
        *,
        token: str | None = None,
    ) -> AccountAllocation | None:
        """原子锁定 N 个账号；库存不足返回 None。可预提供不可猜的链接 token。"""
        want = max(1, int(count))
        commit_started = False
        conn = await self.connect()
        try:
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cur = await conn.execute(
                    "SELECT id, item_id, payload FROM account_pool"
                    " WHERE status = 'available' AND (item_id = ? OR item_id = '*')"
                    " ORDER BY CASE WHEN item_id = ? THEN 0 ELSE 1 END, id LIMIT ?",
                    (item_id, item_id, want),
                )
                rows = await cur.fetchall()
                if len(rows) < want:
                    await conn.rollback()
                    return None

                token = token or secrets.token_urlsafe(32)
                ts = now_iso()
                expires_at = (datetime.now() + timedelta(days=max(1, int(ttl_days)))).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                accounts: list[dict[str, Any]] = []
                for row in rows:
                    accounts.append(self._decrypt_pool_payload(str(row["payload"])))
                for row in rows:
                    await conn.execute(
                        "UPDATE account_pool SET status = 'assigned', link_token = ?,"
                        " order_id = ?, buyer_id = ?, assigned_at = ? WHERE id = ?",
                        (token, order_id, buyer_id, ts, row["id"]),
                    )
                await conn.execute(
                    "INSERT INTO account_links"
                    " (token, order_id, item_id, account_count, expires_at, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (token, order_id, item_id, len(rows), expires_at, ts),
                )
                commit_started = True
                await conn.commit()
                return AccountAllocation(
                    token=token,
                    item_id=item_id,
                    order_id=order_id,
                    accounts=accounts,
                    expires_at=expires_at,
                )
            except Exception:
                await conn.rollback()
                raise
            finally:
                await conn.close()
        except asyncio.CancelledError:
            if commit_started and token is not None:
                try:
                    await self.release_account_link(token)
                except Exception:
                    logger.exception("账号分配取消后释放链接 %s 失败", token)
            raise

    async def release_account_link(self, token: str) -> int:
        """发货失败时把账号放回池子并删掉链接；返回恢复的账号数。"""
        conn = await self.connect()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT token FROM account_links WHERE token = ?", (token,)
            )
            if await cur.fetchone() is None:
                await conn.rollback()
                return 0
            cur = await conn.execute(
                "UPDATE account_pool SET status = 'available', link_token = NULL,"
                " order_id = NULL, buyer_id = NULL, assigned_at = NULL"
                " WHERE link_token = ?",
                (token,),
            )
            restored = int(cur.rowcount or 0)
            await conn.execute("DELETE FROM account_links WHERE token = ?", (token,))
            await conn.commit()
            return restored
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()

    async def get_account_link(self, token: str) -> dict[str, Any] | None:
        """读买家链接及账号明文；调用方负责判断是否过期。"""
        link = await self.fetch_one("SELECT * FROM account_links WHERE token = ?", (token,))
        if link is None:
            return None
        rows = await self.fetch_all(
            "SELECT payload FROM account_pool WHERE link_token = ? ORDER BY id", (token,)
        )
        accounts = [self._decrypt_pool_payload(str(row["payload"])) for row in rows]
        link["accounts"] = accounts
        link["expired"] = str(link["expires_at"]) <= now_iso()
        return link

    async def touch_account_link(self, token: str) -> None:
        await self.execute(
            "UPDATE account_links SET last_viewed_at = ? WHERE token = ?",
            (now_iso(), token),
        )

    async def list_account_links(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self.fetch_all(
            "SELECT token, order_id, item_id, account_count, expires_at, created_at,"
            " last_viewed_at FROM account_links ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        )

    async def purge_expired_account_links(self) -> dict[str, int]:
        """物理删除过期链接和账号；返回删除数量。"""
        ts = now_iso()
        conn = await self.connect()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT token FROM account_links WHERE expires_at <= ?", (ts,)
            )
            tokens = [str(row["token"]) for row in await cur.fetchall()]
            if not tokens:
                await conn.rollback()
                return {"links": 0, "accounts": 0}
            placeholders = ",".join("?" for _ in tokens)
            cur = await conn.execute(
                f"DELETE FROM account_pool WHERE link_token IN ({placeholders})",  # noqa: S608
                tokens,
            )
            accounts = int(cur.rowcount or 0)
            await conn.execute(
                f"DELETE FROM account_links WHERE token IN ({placeholders})",  # noqa: S608
                tokens,
            )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()

        # secure_delete 清掉页内内容，再截断 WAL，避免过期账号残留在日志里
        conn = await self.connect()
        try:
            await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            await conn.close()
        return {"links": len(tokens), "accounts": accounts}

    # ---------------------------------------------------------------- 订单

    async def delivered_order_exists(self, account_id: int, order_id: str | None) -> bool:
        """已发货、发送中/结果未知、待人工处理或已耐久预占的订单，不允许自动重放。

        2018K 明确失败可重试；建卡超时或小小怪建卡结果未知时必须先人工核对。
        """
        if not order_id:
            return False
        row = await self.fetch_one(
            "SELECT id FROM orders WHERE account_id = ? AND order_id = ? "
            "AND status IN ('delivered', 'sending', 'send_unknown', 'confirm_unknown', "
            "'upstream_unknown', 'confirmed_send_failed', 'resource_cleanup_failed', "
            "'xxgkami_provisioning', 'xxgkami_unknown', 'xxgkami_manual')",
            (account_id, order_id),
        )
        return row is not None

    #: 允许写进 orders / messages 的列名。字段名是代码里写死的常量，
    #: 但拼 SQL 的地方显式收口一下，免得哪天有人把外部字符串递进来。
    _ORDER_COLUMNS = frozenset({
        "account_id", "order_id", "item_id", "buyer_id", "buyer_name", "rule_id",
        "card_id", "content", "amount_cny", "quantity", "quota_usd", "duration_days", "software_id",
        "api_key_id", "card_code", "status", "detail", "created_at",
    })
    _MESSAGE_COLUMNS = frozenset({
        "account_id", "chat_id", "sender_id", "sender_name", "item_id", "order_id",
        "content", "kind", "msg_type", "created_at",
    })

    @classmethod
    def _checked_columns(cls, fields: dict[str, Any], allowed: frozenset[str]) -> list[str]:
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许的列名：{sorted(unknown)}")
        return list(fields)

    #: 小小怪一旦预占，必须人工核对后才能解除；审计/其他路径不得降级。
    _XXGKAMI_BLOCKED = frozenset({
        "xxgkami_provisioning", "xxgkami_unknown", "xxgkami_manual",
        "resource_cleanup_failed",
    })

    #: mark_sending 不允许覆盖的状态：已发出、结果需人工处理，或正由另一条路径发送。
    _SENDING_CLAIM_BLOCKED = frozenset({
        "delivered", "sending", "send_unknown", "confirm_unknown", "upstream_unknown", "topup_unknown",
        "confirmed_send_failed", "resource_cleanup_failed",
    }) | _XXGKAMI_BLOCKED

    async def mark_sending(
        self, *, claim_status: str = "sending", **fields: Any
    ) -> bool:
        """原子认领发货：把订单从「可重试」推进到 sending。

        两条触发路径（IM 推送 + 订单轮询）各自决策、各自锁卡后，都调
        record_order 写 sending 时谁也拦不住谁，最后同一单会发两张卡。
        这里用 BEGIN IMMEDIATE + 状态条件更新做认领：
        delivered / sending / send_unknown / upstream_unknown 一律拒绝，明确失败状态允许重试。
        返回 True 表示本次抢到了发送权。
        """
        if claim_status not in ("sending", "xxgkami_provisioning"):
            raise ValueError("不允许的认领状态")
        fields["status"] = claim_status
        fields.setdefault("created_at", now_iso())
        names = self._checked_columns(fields, self._ORDER_COLUMNS)
        account_id = fields.get("account_id")
        order_id = fields.get("order_id")

        if not order_id:
            columns = ", ".join(names)
            placeholders = ", ".join("?" for _ in names)
            await self.execute(
                f"INSERT INTO orders ({columns}) VALUES ({placeholders})",  # noqa: S608
                tuple(fields.values()),
            )
            return True

        conn = await self.connect()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT id, status FROM orders WHERE account_id = ? AND order_id = ?",
                (account_id, order_id),
            )
            existing = await cur.fetchone()
            if existing is None:
                columns = ", ".join(names)
                placeholders = ", ".join("?" for _ in names)
                await conn.execute(
                    f"INSERT INTO orders ({columns}) VALUES ({placeholders})",  # noqa: S608
                    tuple(fields.values()),
                )
                await conn.commit()
                return True

            previous_status = str(existing["status"] or "")
            if previous_status in self._SENDING_CLAIM_BLOCKED:
                await conn.rollback()
                return False

            update_fields = dict(fields)
            update_fields.pop("created_at", None)
            assignments = ", ".join(
                f"{key} = ?" for key in update_fields if key != "account_id"
            )
            values = tuple(
                value for key, value in update_fields.items() if key != "account_id"
            )
            cur = await conn.execute(
                f"UPDATE orders SET {assignments} WHERE id = ? AND status = ?",  # noqa: S608
                (*values, int(existing["id"]), previous_status),
            )
            if not (cur.rowcount or 0):
                await conn.rollback()
                return False
            await conn.commit()
            return True
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()

    async def record_order(self, *, claim_token: str | None = None, **fields: Any) -> int:
        """记录一次发货。

        同一 (账号, 订单号) 只保留一行；「查 + 写」放在同一个 BEGIN IMMEDIATE
        写事务里，避免推送和轮询同时 INSERT 撞唯一索引，导致发货后被误判失败。
        """
        fields.setdefault("created_at", now_iso())
        names = self._checked_columns(fields, self._ORDER_COLUMNS)
        account_id = fields.get("account_id")
        order_id = fields.get("order_id")

        if not order_id:
            columns = ", ".join(names)
            placeholders = ", ".join("?" for _ in names)
            return await self.execute(
                f"INSERT INTO orders ({columns}) VALUES ({placeholders})",  # noqa: S608
                tuple(fields.values()),
            )

        conn = await self.connect()
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                "SELECT id, status, detail FROM orders WHERE account_id = ? AND order_id = ?",
                (account_id, order_id),
            )
            existing = await cur.fetchone()
            if existing is not None:
                update_fields = dict(fields)
                previous_status = str(existing["status"] or "")
                if (
                    previous_status == "delivered"
                    and update_fields.get("status", previous_status) != "delivered"
                ):
                    # 任何已完成订单都不能被另一路迟到的失败/审计覆盖。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status == "sending"
                    and update_fields.get("status") == "resource_cleanup_failed"
                    and (
                        not claim_token
                        or "delivery_claim:" + claim_token not in str(existing["detail"] or "")
                    )
                ):
                    # Only the owner of a durable claim may replace it with cleanup failure.
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status == "sending"
                    and update_fields.get("status", previous_status)
                    not in {
                        "sending", "send_failed", "confirm_failed", "send_unknown",
                        "confirm_unknown", "upstream_unknown", "confirmed_send_failed",
                        "resource_cleanup_failed", "delivered",
                    }
                ):
                    # 已认领的发货不能被迟到的 blocked/准备失败审计重新打开。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status in {"send_unknown", "confirm_unknown"}
                    and update_fields.get("status", previous_status)
                    not in {"send_unknown", "confirm_unknown", "delivered"}
                ):
                    # 发送/确认结果未知时不能被低可信审计降级并自动重试。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status == "upstream_unknown"
                    and update_fields.get("status", previous_status)
                    not in {"upstream_unknown", "delivered"}
                ):
                    # 2018K 超时后可能已建卡，迟到失败记录不能重新开放订单重试。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status in {"confirmed_send_failed", "resource_cleanup_failed"}
                    and update_fields.get("status", previous_status)
                    not in {previous_status, "delivered"}
                ):
                    # 需人工处理的订单只能由明确完成的 delivered 覆盖。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status in self._XXGKAMI_BLOCKED
                    and update_fields.get("status", previous_status)
                    not in self._XXGKAMI_BLOCKED | {"delivered"}
                ):
                    # 另一路旧决策的失败/blocked 日志不能解除非幂等建卡预占。
                    await conn.rollback()
                    return int(existing["id"])
                if (
                    previous_status == "blocked"
                    and update_fields.get("status") != "blocked"
                    and "detail" in update_fields
                ):
                    update_fields["detail"] = (
                        str(update_fields.get("detail") or "")
                        + "（此前曾拦截：" + str(existing["detail"] or "") + "）"
                    )
                assignments = ", ".join(
                    f"{key} = ?" for key in update_fields if key != "account_id"
                )
                values = tuple(
                    value for key, value in update_fields.items() if key != "account_id"
                )
                await conn.execute(
                    f"UPDATE orders SET {assignments} WHERE id = ?",  # noqa: S608
                    (*values, int(existing["id"])),
                )
                await conn.commit()
                return int(existing["id"])

            columns = ", ".join(names)
            placeholders = ", ".join("?" for _ in names)
            cur = await conn.execute(
                f"INSERT INTO orders ({columns}) VALUES ({placeholders})",  # noqa: S608
                tuple(fields.values()),
            )
            await conn.commit()
            return int(cur.lastrowid or 0)
        except Exception:
            await conn.rollback()
            raise
        finally:
            await conn.close()

    async def list_orders(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self.fetch_all("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,))

    # ---------------------------------------------------------------- 消息

    async def log_message(self, **fields: Any) -> int:
        fields.setdefault("created_at", now_iso())
        fields.setdefault("msg_type", "chat")
        names = self._checked_columns(fields, self._MESSAGE_COLUMNS)
        columns = ", ".join(names)
        placeholders = ", ".join("?" for _ in names)
        return await self.execute(
            f"INSERT INTO messages ({columns}) VALUES ({placeholders})",  # noqa: S608 - 列名已过白名单
            tuple(fields.values()),
        )

    async def last_chat_id(self, account_id: int, sender_id: str, item_id: str = "") -> str | None:
        """这个买家针对**这个商品**最近一次出现在哪个会话里。

        订单触发的发货本来要 create_chat 走一次 WS 往返才能拿到会话 ID；
        如果他之前聊过天（绝大多数情况都聊过），数据库里就有现成的，直接用。

        必须连商品一起匹配：闲鱼的会话是按「买家 × 商品」分开的，
        拿另一个商品的会话发消息，买家会在错误的窗口里看到卡密。
        """
        if not sender_id or not item_id:
            return None
        row = await self.fetch_one(
            "SELECT chat_id FROM messages WHERE account_id = ? AND sender_id = ? AND item_id = ?"
            " AND chat_id IS NOT NULL AND chat_id != '' ORDER BY id DESC LIMIT 1",
            (account_id, sender_id, item_id),
        )
        if not row:
            return None
        chat_id = str(row["chat_id"] or "").strip()
        return chat_id or None

    async def backfill_buyer_name(self, account_id: int, buyer_id: str, name: str) -> int:
        """把这个买家历史上「没名字」的记录补成真昵称，返回改动行数。

        为什么要回填：交易卡片本身不带昵称，付款那一刻只知道「有人下单了」，
        于是流水里先写成「买家」。等从订单接口拿到真名（或者他终于说了第一句话），
        之前那几条已经落库了 —— 不回填的话页面和令牌名里就一直是「买家」，
        事后根本对不上是谁买的。

        「要不要覆盖」交给 is_placeholder_name 判断，和解析层用同一把尺子，
        所以「等待你发货」这类被误当昵称的卡片标题也会一并纠正。
        """
        from .codec import is_placeholder_name

        if not account_id or not buyer_id or not name or is_placeholder_name(name):
            return 0

        changed = 0
        conn = await self.connect()
        try:
            for table, id_column, name_column in (
                ("messages", "sender_id", "sender_name"),
                ("orders", "buyer_id", "buyer_name"),
            ):
                cur = await conn.execute(
                    f"SELECT id, {name_column} AS name FROM {table}"  # noqa: S608 - 表名/列名都是字面量
                    f" WHERE account_id = ? AND {id_column} = ?",
                    (account_id, buyer_id),
                )
                rows = await cur.fetchall()
                stale = [(int(row["id"]),) for row in rows if is_placeholder_name(row["name"])]
                if not stale:
                    continue
                await conn.executemany(
                    f"UPDATE {table} SET {name_column} = ? WHERE id = ?",  # noqa: S608
                    [(name, row_id) for (row_id,) in stale],
                )
                changed += len(stale)
            await conn.commit()
        finally:
            await conn.close()
        return changed

    async def backfill_buyer_name_by_order(
        self, account_id: int, order_id: str, name: str, buyer_id: str = ""
    ) -> int:
        """按订单号纠正同一笔交易下所有「买家」占位记录。

        交易卡片有时把 sender_id 写成通知服务号，而不是真实买家；
        只按 sender_id 回填会漏掉同一订单的其他卡片。订单号是这笔交易
        共有的锚点，用它把名字和真实买家 ID 一起补齐。
        """
        from .codec import is_placeholder_name

        order_id = str(order_id or "").strip()
        name = str(name or "").strip()
        buyer_id = str(buyer_id or "").strip()
        if not account_id or not order_id or not name or is_placeholder_name(name):
            return 0

        changed = 0
        conn = await self.connect()
        try:
            rows = await conn.execute(
                "SELECT id, sender_id, sender_name, msg_type FROM messages"
                " WHERE account_id = ? AND order_id = ?",
                (account_id, order_id),
            )
            updates: list[tuple[str, str, int]] = []
            for row in await rows.fetchall():
                stale = is_placeholder_name(row["sender_name"])
                trade = str(row["msg_type"] or "") == "trade"
                new_sender = buyer_id if buyer_id and trade else str(row["sender_id"] or "")
                new_name = name if stale else str(row["sender_name"] or "")
                if new_name != str(row["sender_name"] or "") or new_sender != str(row["sender_id"] or ""):
                    updates.append((new_name, new_sender, int(row["id"])))
            if updates:
                await conn.executemany(
                    "UPDATE messages SET sender_name = ?, sender_id = ? WHERE id = ?",
                    updates,
                )
                changed += len(updates)

            order_rows = await conn.execute(
                "SELECT id, buyer_name FROM orders WHERE account_id = ? AND order_id = ?",
                (account_id, order_id),
            )
            order_updates: list[tuple[str, int]] = []
            for row in await order_rows.fetchall():
                if is_placeholder_name(row["buyer_name"]):
                    order_updates.append((name, int(row["id"])))
            if order_updates:
                await conn.executemany(
                    "UPDATE orders SET buyer_name = ? WHERE id = ?", order_updates
                )
                changed += len(order_updates)
            await conn.commit()
        finally:
            await conn.close()
        return changed

    async def repair_placeholder_buyer_names(self, account_id: int) -> int:
        """把库里「名字不是名字」的记录，按同一买家的聊天记录纠正一遍。

        只查本地：一个买家只要在聊天里说过一句话，我们手上就有真名，
        没必要为了修一条旧记录去打接口（那才是真的会招风控）。

        存在的理由：付款卡片本身不带昵称，发货那一刻如果还没拿到真名，
        记录就先落地成「买家」或卡片标题了。新逻辑会在发货前补名，
        但历史数据得有人扫一遍，否则页面上永远显示「买家」。返回改动行数。
        """
        rows = await self.fetch_all(
            "SELECT buyer_id AS who FROM orders WHERE account_id = ? AND buyer_id != ''"
            " UNION SELECT sender_id AS who FROM messages WHERE account_id = ? AND sender_id != ''"
            " LIMIT 500",
            (account_id, account_id),
        )
        if not rows:
            return 0

        from .codec import is_placeholder_name

        changed = 0
        for row in rows:
            buyer_id = str(row["who"] or "").strip()
            if not buyer_id:
                continue
            name = await self.known_buyer_name(account_id, buyer_id)
            if not name or is_placeholder_name(name):
                continue
            changed += await self.backfill_buyer_name(account_id, buyer_id, name)
        return changed
    async def known_buyer_name(self, account_id: int, sender_id: str) -> str | None:
        """这个买家**可信**的昵称（以前在真人聊天里出现过的那个）。

        为什么需要它：交易卡片里的 reminderTitle 是卡片标题（「等待你发货」），
        不是昵称。只靠当条消息取名，就会在 2018K 后台留下
        「等待你发货#5127561614038013111」这种谁也认不出来的令牌名。
        聊天记录里他真实说过的消息带的是真昵称，翻一条出来用。
        """
        from .codec import is_placeholder_name

        if not sender_id:
            return None
        rows = await self.fetch_all(
            "SELECT sender_name FROM messages WHERE account_id = ? AND sender_id = ?"
            " AND sender_name IS NOT NULL AND sender_name != '' ORDER BY id DESC LIMIT 20",
            (account_id, sender_id),
        )
        for row in rows:
            name = str(row["sender_name"] or "").strip()
            if name and not is_placeholder_name(name):
                return name
        return None

    # ---------------------------------------------------- 外部消息去重

    async def messages_seen(self, account_id: int, keys: Sequence[str]) -> set[str]:
        """这些消息键里，哪些已经处理过了。

        推送和「拉会话列表」两条路会拿到同一条消息，重启后又会把最近一页
        再拉一遍；不记一下就会重复自动回复。用独立的表记，别污染消息流水。
        """
        keys = [k for k in keys if k]
        if not keys:
            return set()
        placeholders = ", ".join("?" for _ in keys)
        rows = await self.fetch_all(
            # 只拼接 "?" 占位符，值全部走参数绑定
            f"SELECT msg_key FROM seen_messages WHERE account_id = ? AND msg_key IN ({placeholders})",  # noqa: S608
            (account_id, *keys),
        )
        return {str(row["msg_key"]) for row in rows}

    async def mark_messages_seen(self, account_id: int, keys: Iterable[str]) -> None:
        keys = [k for k in keys if k]
        if not keys:
            return
        ts = now_iso()
        conn = await self.connect()
        try:
            await conn.executemany(
                "INSERT OR IGNORE INTO seen_messages (account_id, msg_key, created_at) VALUES (?, ?, ?)",
                [(account_id, key, ts) for key in keys],
            )
            await conn.commit()
        finally:
            await conn.close()

    async def unmark_messages_seen(self, account_id: int, keys: Iterable[str]) -> int:
        """撤销「已处理」标记；只在消息处理异常路径使用。"""
        keys = [k for k in keys if k]
        if not keys:
            return 0
        placeholders = ", ".join("?" for _ in keys)
        conn = await self.connect()
        try:
            cur = await conn.execute(
                f"DELETE FROM seen_messages WHERE account_id = ? AND msg_key IN ({placeholders})",  # noqa: S608
                (account_id, *keys),
            )
            changed = cur.rowcount or 0
            await conn.commit()
            return changed
        finally:
            await conn.close()

    async def prune_history(self, days: int) -> int:
        """删除 N 天前的消息流水；不删 seen_messages/reply_hits，避免重复回复。"""
        if days <= 0:
            return 0
        conn = await self.connect()
        try:
            cur = await conn.execute(
                "DELETE FROM messages WHERE created_at < datetime('now', 'localtime', ?)",
                (f"-{int(days)} days",),
            )
            deleted = cur.rowcount or 0
            await conn.commit()
            return deleted
        finally:
            await conn.close()

    async def list_messages(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self.fetch_all("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,))

    async def get_order_action(
        self, account_id: int, order_id: str, action: str
    ) -> dict[str, Any] | None:
        """取某个订单某类自动动作的最后执行记录。"""
        return await self.fetch_one(
            "SELECT * FROM order_actions WHERE account_id = ? AND order_id = ? AND action = ?",
            (account_id, str(order_id), action),
        )

    async def set_order_action(
        self, account_id: int, order_id: str, action: str, *, detail: str = ""
    ) -> None:
        """记录某订单动作已执行；重复执行时更新时间。"""
        await self.execute(
            """
            INSERT INTO order_actions (account_id, order_id, action, last_at, detail)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (account_id, order_id, action)
            DO UPDATE SET last_at = excluded.last_at, detail = excluded.detail
            """,
            (account_id, str(order_id), action, now_iso(), detail),
        )

    async def clear_messages(self) -> int:
        """清空消息流水，返回删除条数；订单、规则、卡密都不受影响。"""
        conn = await self.connect()
        try:
            cur = await conn.execute("DELETE FROM messages")
            await conn.commit()
            return int(cur.rowcount or 0)
        finally:
            await conn.close()
