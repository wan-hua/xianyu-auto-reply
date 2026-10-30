"""闲鱼（Goofish）请求签名与设备指纹。

闲鱼 H5 接口的 sign 算法为 md5(token & t & appKey & data)，
其中 token 取自 Cookie _m_h5_tk 的下划线前一段，t 为毫秒时间戳。
"""

from __future__ import annotations

import hashlib
import random
import re
import time

_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

#: 网页端固定的 mtop appKey
MTOP_APP_KEY = "34839810"


def generate_mid() -> str:
    """生成消息 id。"""
    return f"{int(1000 * random.random())}{int(time.time() * 1000)} 0"


def generate_uuid() -> str:
    """生成发送消息用的 uuid。"""
    return f"-{int(time.time() * 1000)}1"


def generate_device_id(user_id: str) -> str:
    """按闲鱼前端逻辑生成设备 id，尾部拼接用户 id。

    关键：同一账号必须每次生成**完全相同**的 deviceId。

    闲鱼的风控会把 deviceId 当成设备指纹：如果每次重连都随机换一个，
    服务端会认为「同一账号突然换设备登录」，很容易返回
    FAIL_SYS_USER_VALIDATE / RGV587_ERROR（滑块/被挤爆）。
    参考 xianyu-pilot 的做法，用 unb 当随机种子做确定性生成：
    token 刷新、进程重启都不改变设备身份。
    """
    rng = random.Random(str(user_id or ""))
    out: list[str] = []
    for i in range(36):
        if i in (8, 13, 18, 23):
            out.append("-")
        elif i == 14:
            out.append("4")
        else:
            rand = int(16 * rng.random())
            out.append(_CHARS[(rand & 0x3) | 0x8] if i == 19 else _CHARS[rand])
    return "".join(out) + "-" + str(user_id)


def generate_sign(t: str | int, token: str, data: str, app_key: str = MTOP_APP_KEY) -> str:
    """计算 mtop 接口签名。"""
    # 算法由闲鱼协议规定（md5(token&t&appKey&data)），不是我们挑的：
    # 它只用来向对方证明「请求是我们签的」，不承担任何本地安全职责。
    msg = f"{token}&{t}&{app_key}&{data}"
    return hashlib.md5(msg.encode("utf-8")).hexdigest()  # noqa: S324 - 协议要求


def now_ms() -> str:
    """当前毫秒时间戳（字符串）。"""
    return str(int(time.time() * 1000))


#: RFC6265 cookie-name token 集；不合法名字直接丢弃
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_COOKIE_MAX_LEN = 16 * 1024


def sanitize_cookie_string(raw: str) -> str:
    """清洗粘贴进来的 Cookie：去前缀、拆换行、拒绝控制字符和非法名字。

    宽容格式（Cookie: 前缀、换行分隔），但不宽容内容：
    值里出现 CR/LF/NUL 会直接丢弃该条，避免把响应头注入面带进请求头。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if len(text) > _COOKIE_MAX_LEN:
        text = text[:_COOKIE_MAX_LEN]
    pairs: list[str] = []
    for chunk in re.split(r"[;\n\r]+", text):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not _COOKIE_NAME_RE.match(name):
            continue
        if any(ord(ch) < 0x20 or ch == "\x7f" for ch in value):
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def parse_cookies(cookie_str: str) -> dict[str, str]:
    """把浏览器复制出来的 Cookie 字符串解析成字典。"""
    cookies: dict[str, str] = {}
    for chunk in sanitize_cookie_string(cookie_str).split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        cookies[key.strip()] = value.strip()
    return cookies


def h5_token(cookie_str: str) -> str:
    """从 Cookie 中提取 _m_h5_tk 的 token 段。"""
    raw = parse_cookies(cookie_str).get("_m_h5_tk", "")
    return raw.split("_")[0] if raw else ""
