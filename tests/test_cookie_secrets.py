"""账号 Cookie 加密落库测试。"""

from __future__ import annotations

import sqlite3

from app.db import Database
from app.sign import sanitize_cookie_string


async def test_cookie_is_encrypted_at_rest_and_roundtrips(tmp_path):
    db = Database(tmp_path / "cookie.db")
    await db.init()
    account_id = await db.upsert_account("主号", "unb=123; _m_h5_tk=abc_1")
    raw = sqlite3.connect(db.path).execute(
        "SELECT cookie FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()[0]
    assert raw.startswith("enc:v1:")
    assert "unb=123" not in raw

    account = await db.get_account(account_id)
    assert account is not None
    assert account["cookie"] == "unb=123; _m_h5_tk=abc_1"
    assert (tmp_path / "cookie.key").exists()


def test_cookie_sanitizer_strips_header_injection_and_prefix():
    raw = "Cookie: unb=1; _m_h5_tk=abc_1\r\nX-Evil: 1; bad name=2; cookie2=ok"
    cleaned = sanitize_cookie_string(raw)
    assert cleaned == "unb=1; _m_h5_tk=abc_1; cookie2=ok"
    assert "\r" not in cleaned and "\n" not in cleaned
