"""账号池文件解析。

支持三种输入：
  * JSON：单个对象、对象数组，或 {"accounts": [...]} / {"data": [...]}
  * JSONL：一行一个 JSON 对象
  * TXT：每行 `账号----密码`、`账号|密码`、`uin=...&password=...` 或空格分隔

解析层只做字段归一化，不碰数据库；uin 是去重键，password 是买家登录必需项。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from io import StringIO
from typing import Any

#: 单次导入上限，避免一个超大文件把进程内存打满
MAX_ACCOUNTS = 5000

#: 真实账号 JSON 的字段名（截图里的字段都在这里）；其余字段原样保留
KNOWN_FIELDS = (
    "uin",
    "password",
    "device_id",
    "reg_time",
    "s2_sign",
    "token",
    "ticket",
    "session_id",
    "access_token",
    "refresh_token",
    "isnewuser",
    "apiid",
    "version",
)

_ALIASES = {
    "account": "uin",
    "username": "uin",
    "user": "uin",
    "user_id": "uin",
    "userid": "uin",
    "pass": "password",
    "pwd": "password",
    "passwd": "password",
    "regtime": "reg_time",
    "register_time": "reg_time",
    "registertime": "reg_time",
    "deviceid": "device_id",
    "s2sign": "s2_sign",
    "sessionid": "session_id",
    "accesstoken": "access_token",
    "refreshtoken": "refresh_token",
    "is_new_user": "isnewuser",
    "isnew": "isnewuser",
    "api_id": "apiid",
}

#: 纯文本按位置解析时的字段顺序
_POSITIONAL = (
    "uin",
    "password",
    "reg_time",
    "token",
    "ticket",
    "s2_sign",
    "device_id",
    "session_id",
    "access_token",
    "refresh_token",
    "isnewuser",
    "apiid",
    "version",
)

_KEY_VALUE_RE = re.compile(r"(?:^|[&\s])([A-Za-z_][A-Za-z0-9_]*)=([^&\s]+)")


@dataclass(slots=True)
class ParsedAccounts:
    """解析结果：能用的账号 + 被跳过的原因。"""

    accounts: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.accounts)


def _canonical_key(key: str) -> str:
    raw = str(key or "").strip()
    return _ALIASES.get(raw.lower(), raw)


def _clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip()
    return value


def _normalize_account(raw: dict[str, Any], index: int) -> dict[str, Any]:
    """把一条账号对象归一化；缺 uin/password 时抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("不是 JSON 对象")

    out: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        name = _canonical_key(str(key))
        if not name:
            continue
        value = _clean_value(value)
        # 同一个规范字段出现两次时，保留第一个非空值
        if name in out and out[name] not in ("", None):
            continue
        out[name] = value

    uin = str(out.get("uin") or "").strip()
    password = str(out.get("password") or "").strip()
    if not uin:
        raise ValueError("缺少 uin/账号")
    if not password:
        raise ValueError("缺少 password/密码")

    out["uin"] = uin
    out["password"] = password

    # reg_time 统一成整数秒；解析不了就保留原值，页面原样显示
    reg_time = out.get("reg_time")
    if isinstance(reg_time, str) and reg_time.strip().isdigit():
        out["reg_time"] = int(reg_time.strip())
    elif isinstance(reg_time, float):
        out["reg_time"] = int(reg_time)
    return out


def _extract_list(value: Any) -> list[Any] | None:
    """从常见包装里找账号数组：data/list/items/accounts。"""
    if isinstance(value, list):
        return value
    if not isinstance(value, dict):
        return None
    for key in ("accounts", "data", "list", "items", "result"):
        child = value.get(key)
        if isinstance(child, list):
            return child
        if isinstance(child, dict):
            found = _extract_list(child)
            if found is not None:
                return found
    return None


def _parse_json_text(text: str) -> tuple[list[Any] | None, str]:
    """整段 JSON 解析；不是 JSON 时返回 (None, "")，交给逐行解析。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None, ""
    found = _extract_list(data)
    if found is not None:
        return found, ""
    if isinstance(data, dict):
        return [data], ""
    return None, "JSON 顶层不是对象或数组"


def _split_text_fields(line: str) -> list[str] | None:
    """把一行纯文本拆成字段；拆不出来返回 None。"""
    for pattern in (r"\s*-{4,}\s*", r"\s*\|\s*", r"\t+"):
        parts = [part.strip() for part in re.split(pattern, line) if part.strip()]
        if len(parts) >= 2:
            return parts
    pairs = _KEY_VALUE_RE.findall(line)
    if pairs:
        # key=value 形式按字段名走，不按位置
        return [f"{key}={value}" for key, value in pairs]
    parts = line.split()
    if len(parts) >= 2:
        return parts
    return None


def _from_text_line(line: str, index: int) -> dict[str, Any]:
    """解析一行纯文本。"""
    parts = _split_text_fields(line)
    if not parts:
        raise ValueError("这一行拆不出账号和密码")
    if all("=" in part for part in parts):
        obj: dict[str, Any] = {}
        for part in parts:
            key, value = part.split("=", 1)
            obj[key] = value
        return _normalize_account(obj, index)

    obj = {}
    for pos, value in enumerate(parts[:_POSITIONAL.__len__()]):
        obj[_POSITIONAL[pos]] = value
    return _normalize_account(obj, index)


def _iter_line_candidates(text: str, errors: list[str]) -> Iterator[Any]:
    """逐行解析 JSONL/文本，不把所有候选账号同时留在内存中。"""
    for line_no, line in enumerate(StringIO(text), start=1):
        line = line.strip()
        if not line:
            continue
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append(f"第 {line_no} 行 JSON 解析失败：{exc.msg}")
            continue
        if line.startswith("#") or line.startswith("//"):
            continue
        # 跳过表头
        lowered = line.lower()
        if lowered.startswith(("uin----password", "账号----密码", "account----password")):
            continue
        try:
            yield _from_text_line(line, line_no)
        except ValueError as exc:
            errors.append(f"第 {line_no} 行：{exc}")


def parse_accounts(raw_text: str, filename: str = "") -> ParsedAccounts:
    """解析账号文件内容。

    坏行不会让整批失败：能解析的照常导入，错误按「第 N 条」列出来。
    但如果一条都解析不出来，调用方应把 errors 回给用户。
    """
    text = (raw_text or "").lstrip("\ufeff").strip()
    result = ParsedAccounts()
    if not text:
        result.errors.append("文件为空")
        return result

    line_errors: list[str] = []
    json_items, _ = _parse_json_text(text)
    if json_items is not None:
        # shortcut: JSON arrays still use json.loads; stream them if they become the memory bottleneck.
        candidates: list[Any] | Iterator[Any] = json_items
    else:
        candidates = _iter_line_candidates(text, line_errors)

    seen: set[str] = set()
    limit_reported = False
    for index, raw in enumerate(candidates, start=1):
        if len(result.accounts) >= MAX_ACCOUNTS:
            if not limit_reported:
                result.errors.append(f"超过单次导入上限 {MAX_ACCOUNTS} 条，后面的已忽略")
                limit_reported = True
            continue
        if not isinstance(raw, dict):
            result.errors.append(f"第 {index} 条：不是 JSON 对象")
            continue
        try:
            account = _normalize_account(raw, index)
        except ValueError as exc:
            result.errors.append(f"第 {index} 条：{exc}")
            continue
        uin = account["uin"]
        if uin in seen:
            result.errors.append(f"第 {index} 条：uin {uin} 重复，已跳过")
            continue
        seen.add(uin)
        result.accounts.append(account)

    result.errors[:0] = line_errors

    if not result.accounts and not result.errors:
        result.errors.append(f"{filename or '文件'} 里没有可导入的账号")
    return result


def reg_time_text(value: Any) -> str:
    """把 Unix 秒/毫秒时间戳显示成可读时间；不是时间戳就原样返回。"""
    if value is None or value == "":
        return "—"
    try:
        number = float(value)
        if number > 10_000_000_000:  # 毫秒
            number /= 1000
        return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value)
