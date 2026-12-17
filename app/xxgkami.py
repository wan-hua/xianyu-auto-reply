"""小小怪 OpenAPI v1：HPKE 加密、只读自检与单次建卡。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import settings
from .upstream import Provisioned, UpstreamError, mask_card

logger = logging.getLogger(__name__)
LABEL = "xxgkami-openapi-v1"
VERSION = 1
SUITE_ID_KEM = b"KEM\x00\x20"
SUITE_ID_HPKE = b"HPKE\x00\x20\x00\x01\x00\x02"
_INSTANCE_RE = re.compile(r"[A-Za-z0-9]{16}")
_API_KEY_RE = re.compile(r"[0-9a-fA-F]{32}")
_PUBLIC_KEY_RE = re.compile(r"[0-9a-fA-F]{64}")
_B64U_RE = re.compile(r"[A-Za-z0-9_-]+")


class XXGKamiError(UpstreamError):
    """配置错误、只读请求失败或已认证的业务拒绝。"""


class XXGKamiOutcomeUnknown(UpstreamError):
    """建卡请求已发出但无法确认结果，调用方必须禁止自动重放。"""


def _extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()


def _expand(prk: bytes, info: bytes, length: int) -> bytes:
    if not 0 <= length <= 255 * 32:
        raise ValueError("HKDF 输出长度超出范围")
    out = bytearray()
    previous = b""
    for counter in range(1, (length + 31) // 32 + 1):
        previous = hmac.new(prk, previous + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(previous)
    return bytes(out[:length])


def _labeled_extract(salt: bytes, label: str, ikm: bytes, suite_id: bytes) -> bytes:
    return _extract(salt, b"HPKE-v1" + suite_id + label.encode("ascii") + ikm)


def _labeled_expand(prk: bytes, label: str, info: bytes, length: int, suite_id: bytes) -> bytes:
    labeled_info = length.to_bytes(2, "big") + b"HPKE-v1" + suite_id + label.encode("ascii") + info
    return _expand(prk, labeled_info, length)


def _raw_public(key: X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _kem_encap(recipient_public: bytes) -> tuple[bytes, bytes]:
    ephemeral = X25519PrivateKey.generate()
    enc = _raw_public(ephemeral.public_key())
    dh = ephemeral.exchange(X25519PublicKey.from_public_bytes(recipient_public))
    eae_prk = _labeled_extract(b"", "eae_prk", dh, SUITE_ID_KEM)
    return enc, _labeled_expand(eae_prk, "shared_secret", enc + recipient_public, 32, SUITE_ID_KEM)


def kem_decap(recipient_private: bytes, enc: bytes, recipient_public: bytes) -> bytes:
    """DHKEM 解封装，用于协议向量及本地互通验证。"""
    if len(recipient_private) != 32 or len(enc) != 32 or len(recipient_public) != 32:
        raise ValueError("X25519 密钥长度异常")
    dh = X25519PrivateKey.from_private_bytes(recipient_private).exchange(X25519PublicKey.from_public_bytes(enc))
    eae_prk = _labeled_extract(b"", "eae_prk", dh, SUITE_ID_KEM)
    return _labeled_expand(eae_prk, "shared_secret", enc + recipient_public, 32, SUITE_ID_KEM)


def _key_schedule(shared_secret: bytes, info: bytes) -> tuple[bytes, bytes, bytes]:
    psk_id_hash = _labeled_extract(b"", "psk_id_hash", b"", SUITE_ID_HPKE)
    info_hash = _labeled_extract(b"", "info_hash", info, SUITE_ID_HPKE)
    context = bytes(1) + psk_id_hash + info_hash
    secret = _labeled_extract(shared_secret, "secret", b"", SUITE_ID_HPKE)
    return (
        _labeled_expand(secret, "key", context, 32, SUITE_ID_HPKE),
        _labeled_expand(secret, "base_nonce", context, 12, SUITE_ID_HPKE),
        _labeled_expand(secret, "exp", context, 32, SUITE_ID_HPKE),
    )


def _export_secret(exporter_secret: bytes, context: bytes, length: int) -> bytes:
    return _labeled_expand(exporter_secret, "sec", context, length, SUITE_ID_HPKE)


def _response_keys(exporter_secret: bytes, rid: str) -> tuple[bytes, bytes]:
    # RFC 9180 Export 在普通 HKDF 之前，不能直接把 raw exporter_secret 当 ikm。
    secret = _export_secret(exporter_secret, (LABEL + " response").encode("ascii"), 32)
    prk = _extract(rid.encode("ascii"), secret)
    return (_expand(prk, (LABEL + "/response").encode("ascii"), 32),
            _expand(prk, (LABEL + "/nonce").encode("ascii"), 12))


def canonical_aad(method: str, path: str, kid: str, rid: str, ts: int) -> bytes:
    parts = (LABEL, method.upper(), path, kid, rid, str(ts))
    return b"\x00".join(part.encode("ascii") for part in parts)


def response_aad(rid: str, status: int) -> bytes:
    return rid.encode("ascii") + b"\x00" + str(status).encode("ascii")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _from_b64u(value: str) -> bytes:
    if not isinstance(value, str) or not _B64U_RE.fullmatch(value):
        raise ValueError("base64url 字段无效")
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _b64u(decoded) != value:
        raise ValueError("base64url 编码不规范")
    return decoded


def seal_request(recipient_public_hex: str, kid: str, method: str, path: str, rid: str, ts: int, payload: Any) -> tuple[dict[str, Any], bytes]:
    enc, shared_secret = _kem_encap(bytes.fromhex(recipient_public_hex))
    aad = canonical_aad(method, path, kid, rid, ts)
    key, nonce, exporter = _key_schedule(shared_secret, aad)
    plaintext = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return ({"v": VERSION, "kid": kid, "rid": rid, "ts": ts, "enc": _b64u(enc), "ct": _b64u(ciphertext)}, exporter)


def open_response(exporter_secret: bytes, rid: str, status: int, envelope: Any) -> bytes:
    if (not isinstance(envelope, dict) or type(envelope.get("v")) is not int
            or envelope["v"] != VERSION or envelope.get("rid") != rid):
        raise ValueError("加密响应信封校验失败")
    key, nonce = _response_keys(exporter_secret, rid)
    return AESGCM(key).decrypt(nonce, _from_b64u(envelope["ct"]), response_aad(rid, status))


def _validate_credentials(instance_id: str, api_key: str) -> None:
    if not isinstance(instance_id, str) or not _INSTANCE_RE.fullmatch(instance_id):
        raise XXGKamiError("小小怪实例 ID 必须是 16 位字母数字")
    if not isinstance(api_key, str) or not _API_KEY_RE.fullmatch(api_key):
        raise XXGKamiError("小小怪造卡密钥必须是 32 位十六进制字符串")


def _validate_days(days: int) -> None:
    if type(days) is not int or not 0 <= days <= 365:
        raise XXGKamiError("小小怪卡密天数须为 0 或 1～365 的整数")


def _failure_message(body: dict[str, Any]) -> str:
    # 只回显已知文案；任意上游文本可能包含密钥或卡串，不能送入日志/面板。
    messages = {
        "Invalid Instance ID": "小小怪实例 ID 无效",
        "Instance is disabled": "小小怪实例已停用",
        "Invalid API Key": "小小怪造卡密钥无效",
        "API Key is disabled": "小小怪造卡密钥已停用",
        "API Key does not belong to this instance": "小小怪造卡密钥不属于该实例",
    }
    message = body.get("message")
    return messages.get(message, "小小怪拒绝请求，请检查实例、密钥及卡密规格") if isinstance(message, str) else "小小怪拒绝请求"


class XXGKamiClient:
    """默认无重试、无重定向；每个实例使用自己的造卡密钥。"""

    def __init__(self, *, base_url: str | None = None, timeout: float = 15.0, http: httpx.AsyncClient | None = None) -> None:
        try:
            url = httpx.URL(base_url if base_url is not None else settings.xxgkami_api_base)
        except (ValueError, TypeError, httpx.InvalidURL):
            raise XXGKamiError("小小怪 API 地址无效") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise XXGKamiError("小小怪 API 地址须为不含凭证、查询或片段的 HTTP(S) 地址")
        self.base_url = str(url).rstrip("/")
        self.timeout = timeout
        self._http = http
        self._encryption: dict[str, str] | None = None

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout, follow_redirects=False)
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def health(self) -> dict[str, Any]:
        """只读获取公钥；每次显式自检刷新缓存以支持上游密钥轮换。"""
        self._encryption = None
        try:
            response = await (await self._client()).get(self.base_url + "/v1/health", follow_redirects=False)
            body = response.json()
        except (httpx.HTTPError, ValueError, TypeError, OSError):
            raise XXGKamiError("小小怪健康检查失败，请检查 API 地址和网络") from None
        if response.status_code != 200 or not isinstance(body, dict) or body.get("success") is not True:
            raise XXGKamiError(f"小小怪健康检查失败（HTTP {response.status_code}）")
        data = body.get("data")
        encryption = data.get("encryption") if isinstance(data, dict) else None
        if not isinstance(encryption, dict) or type(encryption.get("version")) is not int or encryption["version"] != VERSION:
            raise XXGKamiError("小小怪健康响应未提供 HPKE v1 加密公钥")
        kid, public_key = encryption.get("kid"), encryption.get("public_key")
        if (not isinstance(kid, str) or not 1 <= len(kid) <= 64
                or any(not 33 <= ord(char) <= 126 for char in kid)
                or not isinstance(public_key, str) or not _PUBLIC_KEY_RE.fullmatch(public_key)):
            raise XXGKamiError("小小怪健康响应的加密公钥无效")
        self._encryption = {"kid": kid, "public_key": public_key}
        return body

    async def _sealed_post(self, route: str, payload: dict[str, Any], *, creates_card: bool = False) -> dict[str, Any]:
        encryption = self._encryption
        if encryption is None:
            await self.health()
            encryption = self._encryption
        if encryption is None:
            raise XXGKamiError("小小怪加密公钥不可用")
        rid = _b64u(secrets.token_bytes(16))
        url = httpx.URL(self.base_url + route)
        try:
            # 使用最终 URL 的百分号编码路径，保留 /api 前缀且不包含 query。
            envelope, exporter = seal_request(encryption["public_key"], encryption["kid"], "POST", url.raw_path.decode("ascii"), rid, int(time.time()), payload)
        except (ValueError, TypeError, UnicodeError):
            raise XXGKamiError("小小怪加密请求构造失败，尚未发送建卡请求") from None
        error_type = XXGKamiOutcomeUnknown if creates_card else XXGKamiError
        failure = (f"小小怪建卡结果未知（请求 {rid}），请核对后台，勿自动重试" if creates_card
                   else "小小怪连接检测失败，请检查 API 地址、网络和加密设置")
        try:
            # 业务 POST 没有任何自动重试，也不跟随可能重放 POST 的重定向。
            response = await (await self._client()).post(url, json=envelope, follow_redirects=False)
        except (httpx.HTTPError, OSError, TimeoutError):
            raise error_type(failure) from None
        try:
            if response.headers.get("X-XXG-Err") or response.headers.get("X-XXG-Enc") != "1":
                raise ValueError("未返回可认证的加密响应")
            opened = open_response(exporter, rid, response.status_code, response.json())
            body = json.loads(opened.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("业务响应不是对象")
        except (ValueError, TypeError, KeyError, UnicodeError, InvalidTag):
            raise error_type(failure) from None
        if response.status_code == 200 and body.get("success") is True:
            return body
        # 仅已解密认证的 400/401/403 拒绝是确定失败；500 可能发生在创建成功之后。
        if response.status_code in {400, 401, 403} and body.get("success") is False:
            raise XXGKamiError(_failure_message(body))
        raise error_type(failure)

    async def verify_api_key(self, instance_id: str, api_key: str) -> dict[str, Any]:
        """只检查实例和造卡密钥，不生成、核销或使用卡密。"""
        _validate_credentials(instance_id, api_key)
        body = await self._sealed_post("/v1/verify_api_key", {"instance_id": instance_id, "api_key": api_key})
        data = body.get("data")
        if not isinstance(data, dict) or data.get("valid") is not True or data.get("instance_id") != instance_id:
            raise XXGKamiError("小小怪连接检测响应未确认该实例的造卡密钥有效")
        return data

    async def create_card(self, instance_id: str, api_key: str, days: int, *, label: str = "") -> Provisioned:
        _validate_credentials(instance_id, api_key)
        _validate_days(days)
        payload = {"instance_id": instance_id, "api_key": api_key, "count": 1, "card_type": "time",
                   "duration": days, "duration_unit": "permanent" if days == 0 else "days"}
        result = await self._sealed_post("/v1/create_cards", payload, creates_card=True)
        data = result.get("data")
        cards = data.get("cards") if isinstance(data, dict) else None
        card = cards[0] if isinstance(cards, list) and len(cards) == 1 else None
        card_key = card.get("card_key") if isinstance(card, dict) else None
        if (not isinstance(card_key, str) or not card_key or len(card_key) > 4096
                or card_key.strip() != card_key or any(ord(char) < 32 for char in card_key)
                or ("instance_id" in data and data["instance_id"] != instance_id)):
            raise XXGKamiOutcomeUnknown("小小怪建卡结果未知：未返回唯一有效卡密，请核对后台，勿自动重试")
        # 上游当前不读取 remark，label 仅保留在本地订单产物中。
        return Provisioned(card_code=card_key, card_mask=mask_card(card_key), days=days, software_id=instance_id, remark=label)


class XXGKamiProvisioner:
    """适配现有发货流程；无法公开删卡时明确返回人工处理。"""

    def __init__(self, *, client: XXGKamiClient | None = None) -> None:
        # 同一 provider 始终使用同一份地址和凭证；配置热更新由新 provider 接管。
        base_url = settings.xxgkami_api_base
        self._instances = tuple((item.name, item.instance_id, item.api_key) for item in settings.xxgkami_instances)
        self.client = client if client is not None else XXGKamiClient(base_url=base_url)
        self.health_ok: bool | None = None
        self.health_error = ""
        self.health_checked_at = 0.0
        self.health_instances: list[dict[str, Any]] = []

    def health(self) -> dict[str, Any]:
        return {"ok": self.health_ok, "error": self.health_error, "checked_at": self.health_checked_at,
                "instances": [dict(item) for item in self.health_instances], "admin_ok": False,
                "admin_error": "后台无公开删卡 API；失败卡密需人工处理"}

    async def warmup(self, *, quiet: bool = False, check_admin: bool = True) -> None:
        del check_admin
        instances = self._instances
        self.health_checked_at = time.time()
        self.health_instances = []
        if not instances:
            self.health_ok = False
            self.health_error = "没有配置小小怪实例"
            return
        try:
            await self.client.health()
        except XXGKamiError as exc:
            self.health_ok = False
            self.health_error = str(exc)
            if not quiet:
                logger.error("小小怪健康检查失败：%s", exc)
            return
        errors: list[str] = []
        for name, instance_id, api_key in instances:
            error = ""
            try:
                await self.client.verify_api_key(instance_id, api_key)
            except XXGKamiError as exc:
                error = str(exc)
                errors.append(f"{name}: {error}")
            self.health_instances.append({"name": name, "instance_id": instance_id,
                                          "tail": instance_id[-8:], "ok": not error, "error": error})
        self.health_ok = not errors
        self.health_error = errors[0] if errors else ""
        if not quiet and errors:
            logger.error("小小怪实例自检失败：%s", errors[0])

    async def close(self) -> None:
        await self.client.close()

    async def provision(self, instance_id: str, days: int, label: str, username: str = "") -> Provisioned:
        del username
        instance = next((item for item in self._instances if item[1] == instance_id), None)
        if instance is None:
            raise XXGKamiError("规则选择的小小怪实例未配置")
        return await self.client.create_card(instance[1], instance[2], days, label=label)

    async def revoke(self, provisioned: Provisioned) -> tuple[bool, str]:
        del provisioned
        note = "小小怪后台没有公开删卡 API；已生成卡密请人工处理，未自动删除"
        logger.warning(note)
        return False, note
