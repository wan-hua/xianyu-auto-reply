"""Synthetic transport tests; no production API or real credential is used."""
import base64
import json
import os
import shutil
import subprocess
import traceback
from pathlib import Path

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import xxgkami as hpke
from app.config import XXGKamiInstance, settings
from app.upstream import Provisioned
from app.xxgkami import XXGKamiClient, XXGKamiError, XXGKamiOutcomeUnknown, XXGKamiProvisioner

# Public Go/circl vector from the reference protocol, not a production private key.
SK = bytes.fromhex("373a8876f79f9bd354ffed3fe481f685c73e761c20d33b682395694235e69673")
PK = bytes.fromhex("1d682f8bb8b6fea684a63bd478009bc62050d365c18a68803261a055b162925e")
ENC = bytes.fromhex("b1f1b840de7a3241b02748cf9b05b74dc8c5e8451298738817bd76aa8ebe8c2b")
RID = "01JTESTRID0000000000000A"
KID = "server_key_001"
SID = "AbCdEfGhIjKlMn09"
API_KEY = "0123456789abcdef0123456789abcdef"
OTHER_SID = "ZyXwVuTsRqPoNm87"
OTHER_KEY = "abcdef0123456789abcdef0123456789"
CARD = "SYNTHETIC-CARD-012345"
BASE = "https://example.test/api"
REQUEST_CT = bytes.fromhex("7c5a92693e1a83ac48f16e720399a51560a9d046d87a05b417a2833c12178309a27d958495189660c89ae36431da7a80efb9a8c59543f0bd6968e2358de4509d40a59a0f26549dc532ae09fe75384ba5e1e78b")
RESPONSE_CT = bytes.fromhex("f3c6782be7188c6c0914761c2c87ff318a97d49ec57279419af721016086c1def9a3635d68c8275edb079dfb3e56cf")


def b64u(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def vector_context():
    aad = hpke.canonical_aad("POST", "/api/v1/use_card", KID, RID, 1790000000)
    shared = hpke.kem_decap(SK, ENC, PK)
    return aad, hpke._key_schedule(shared, aad)


def test_hpke_matches_public_go_vector():
    aad, (key, nonce, exporter) = vector_context()
    assert aad == b"\x00".join(part.encode() for part in ("xxgkami-openapi-v1", "POST", "/api/v1/use_card", KID, RID, "1790000000"))
    assert aad.count(b"\x00") == 5
    assert AESGCM(key).decrypt(nonce, REQUEST_CT, aad) == b'{"instance_id":"YO0oSRJcmrQhMbIj","card_key":"ABCD-EFGH-IJKL-MNOP"}'
    assert hpke._export_secret(exporter, b"xxgkami-openapi-v1 response", 32).hex() == "0b4f91701736cc4e5e6d331c3af5ef0a4fd1a15959941a3580a7f7ec005bf5f3"
    response_key, response_nonce = hpke._response_keys(exporter, RID)
    assert response_key.hex() == "68db4ac6821620d314692cde72bd5ef93b56a62733183cc4ea9d873719d6d779"
    assert response_nonce.hex() == "7ffc78e7a24207e9c1a6ec9a"
    assert hpke.response_aad(RID, 200).hex() == "30314a54455354524944303030303030303030303030304100323030"
    assert hpke.open_response(exporter, RID, 200, {"v": 1, "rid": RID, "ct": b64u(RESPONSE_CT)}) == b'{"success":true,"message":"ok"}'


@pytest.mark.parametrize("field,value", [(0, "GET"), (1, "/v1/use_card"), (2, "SERVER_KEY_001"), (3, "different-rid"), (4, 1790000001)])
def test_request_aad_tampering_is_rejected(field, value):
    args = ["POST", "/api/v1/use_card", KID, RID, 1790000000]
    args[field] = value
    bad_aad = hpke.canonical_aad(*args)
    key, nonce, _ = hpke._key_schedule(hpke.kem_decap(SK, ENC, PK), bad_aad)
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(nonce, REQUEST_CT, bad_aad)


@pytest.mark.parametrize("version,rid,status", [(2, RID, 200), (True, RID, 200), (1, "wrong-rid", 200), (1, RID, 403)])
def test_response_version_rid_and_http_status_are_bound(version, rid, status):
    _, (_, _, exporter) = vector_context()
    with pytest.raises((ValueError, InvalidTag)):
        hpke.open_response(exporter, RID, status, {"v": version, "rid": rid, "ct": b64u(RESPONSE_CT)})


class SyntheticServer:
    def __init__(self):
        self.host = "example.test"
        self.calls = []
        self.payloads = []
        self.envelopes = []
        self.health_body = {"success": True, "data": {"encryption": {"version": 1, "kid": KID, "public_key": PK.hex()}}}
        self.post_handler = None

    def respond(self, envelope, exporter, body, status=200, *, encrypted=True):
        if not encrypted:
            return httpx.Response(status, json=body)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        key, nonce = hpke._response_keys(exporter, envelope["rid"])
        ct = AESGCM(key).encrypt(nonce, raw, hpke.response_aad(envelope["rid"], status))
        return httpx.Response(status, headers={"X-XXG-Enc": "1"}, json={"v": 1, "rid": envelope["rid"], "ct": b64u(ct)})

    def handle(self, request):
        self.calls.append(request)
        assert request.url.host == self.host
        if request.url.path.endswith("/v1/health"):
            assert request.method == "GET" and not request.url.query
            return httpx.Response(200, json=self.health_body)
        assert request.method == "POST" and not request.url.query
        envelope = json.loads(request.content)
        self.envelopes.append(envelope)
        assert set(envelope) == {"v", "kid", "rid", "ts", "enc", "ct"}
        assert API_KEY.encode() not in request.content
        assert OTHER_KEY.encode() not in request.content
        assert len(decode(envelope["rid"])) == 16 and len(decode(envelope["enc"])) == 32
        aad = hpke.canonical_aad(request.method, request.url.raw_path.decode(), envelope["kid"], envelope["rid"], envelope["ts"])
        shared = hpke.kem_decap(SK, decode(envelope["enc"]), PK)
        key, nonce, exporter = hpke._key_schedule(shared, aad)
        payload = json.loads(AESGCM(key).decrypt(nonce, decode(envelope["ct"]), aad))
        self.payloads.append(payload)
        if self.post_handler is not None:
            return self.post_handler(request, payload, envelope, exporter)
        if request.url.path.endswith("/v1/verify_api_key"):
            return self.respond(envelope, exporter, {"success": True, "data": {"valid": True, "instance_id": payload["instance_id"]}})
        assert request.url.path == "/api/v1/create_cards"
        return self.respond(envelope, exporter, {"success": True, "data": {"instance_id": payload["instance_id"], "cards": [{"card_key": CARD}]}})

    def client(self):
        return XXGKamiClient(base_url=BASE, http=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)))


@pytest.mark.parametrize("days,unit", [(0, "permanent"), (1, "days"), (365, "days")])
async def test_create_encrypts_exact_fields_and_keeps_label_only_locally(days, unit):
    server = SyntheticServer()
    client = server.client()
    result = await client.create_card(SID, API_KEY, days, label="buyer#order-1")
    assert result == Provisioned(CARD, hpke.mask_card(CARD), days, SID, "buyer#order-1")
    assert server.payloads == [{"instance_id": SID, "api_key": API_KEY, "count": 1, "card_type": "time", "duration": days, "duration_unit": unit}]
    assert [r.url.path for r in server.calls] == ["/api/v1/health", "/api/v1/create_cards"]
    assert b"buyer#order-1" not in server.calls[-1].content
    await client.close()
    assert client._http is None


async def test_requests_get_unique_rids_and_ephemeral_keys():
    server = SyntheticServer()
    client = server.client()
    await client.verify_api_key(SID, API_KEY)
    await client.verify_api_key(SID, API_KEY)
    assert server.envelopes[0]["rid"] != server.envelopes[1]["rid"]
    assert server.envelopes[0]["enc"] != server.envelopes[1]["enc"]
    assert len([r for r in server.calls if r.url.path.endswith("/health")]) == 1
    await client.health()
    assert len([r for r in server.calls if r.url.path.endswith("/health")]) == 2
    await client.close()


@pytest.mark.parametrize("days", [-1, 366, 1.5, True, "7", None])
async def test_invalid_days_fail_before_any_transport(days):
    server = SyntheticServer()
    client = server.client()
    with pytest.raises(XXGKamiError):
        await client.create_card(SID, API_KEY, days)
    assert server.calls == []
    await client.close()


@pytest.mark.parametrize("sid,key", [("", API_KEY), ("not-16", API_KEY), (SID, ""), (SID, "z" * 32)])
async def test_invalid_credentials_fail_before_any_transport(sid, key):
    server = SyntheticServer()
    client = server.client()
    with pytest.raises(XXGKamiError):
        await client.create_card(sid, key, 7)
    assert server.calls == []
    await client.close()


@pytest.mark.parametrize("body", [{"success": True}, {"success": False, "data": {}}, {"success": True, "data": {"encryption": {"version": 2}}}, {"success": True, "data": {"encryption": {"version": 1, "kid": KID, "public_key": "z" * 64}}}])
async def test_invalid_health_stops_before_create(body):
    server = SyntheticServer()
    server.health_body = body
    client = server.client()
    with pytest.raises(XXGKamiError):
        await client.create_card(SID, API_KEY, 7)
    assert len(server.calls) == 1 and server.payloads == []
    await client.close()


@pytest.mark.parametrize("failure", ["timeout", "connect", "non_json", "plain", "wrong_rid", "wrong_version", "bool_version", "invalid_ct", "short_ct", "bad_tag", "missing_ct", "list", "missing_card", "empty_cards", "multiple_cards", "empty_card", "wrong_instance", "server_error", "missing_success", "a_error", "redirect"])
async def test_create_uncertain_failures_never_retry_and_never_leak_secrets(failure, caplog):
    server = SyntheticServer()
    def fail(request, payload, envelope, exporter):
        if failure == "timeout":
            raise httpx.ReadTimeout(API_KEY, request=request)
        if failure == "connect":
            raise httpx.ConnectError(API_KEY, request=request)
        if failure == "non_json":
            return httpx.Response(200, headers={"X-XXG-Enc": "1"}, text=API_KEY)
        if failure == "plain":
            return server.respond(envelope, exporter, {"success": True, "data": {"cards": [{"card_key": CARD}]}}, encrypted=False)
        if failure == "a_error":
            return httpx.Response(400, headers={"X-XXG-Err": API_KEY})
        if failure == "redirect":
            return httpx.Response(307, headers={"location": BASE + "/v1/create_cards"})
        if failure == "list":
            return server.respond(envelope, exporter, [])
        if failure == "server_error":
            return server.respond(envelope, exporter, {"success": False, "message": API_KEY}, status=500)
        if failure in {"missing_card", "empty_cards", "multiple_cards", "empty_card", "wrong_instance", "missing_success"}:
            body = {"success": True, "data": {"instance_id": SID, "cards": [{"card_key": CARD}]}}
            if failure == "missing_card":
                body["data"] = {"message": API_KEY}
            elif failure == "empty_cards":
                body["data"]["cards"] = []
            elif failure == "multiple_cards":
                body["data"]["cards"] *= 2
            elif failure == "empty_card":
                body["data"]["cards"][0]["card_key"] = ""
            elif failure == "wrong_instance":
                body["data"]["instance_id"] = OTHER_SID
            else:
                del body["success"]
            return server.respond(envelope, exporter, body)
        response = server.respond(envelope, exporter, {"success": True, "message": API_KEY})
        raw = response.json()
        if failure == "wrong_rid":
            raw["rid"] = "wrong"
        elif failure == "wrong_version":
            raw["v"] = 2
        elif failure == "bool_version":
            raw["v"] = True
        elif failure == "invalid_ct":
            raw["ct"] = "not base64:" + API_KEY
        elif failure == "short_ct":
            raw["ct"] = "AQ"
        elif failure == "missing_ct":
            del raw["ct"]
        else:
            ct = bytearray(decode(raw["ct"]))
            ct[-1] ^= 1
            raw["ct"] = b64u(ct)
        return httpx.Response(200, json=raw, headers={"X-XXG-Enc": "1"})
    server.post_handler = fail
    client = server.client()
    with pytest.raises(XXGKamiOutcomeUnknown) as caught:
        await client.create_card(SID, API_KEY, 7)
    assert len(server.payloads) == 1
    error_text = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert API_KEY not in error_text and CARD not in error_text
    assert "未知" in str(caught.value)
    await client.close()


@pytest.mark.parametrize("status,message", [(400, API_KEY), (401, "Invalid API Key"), (403, "API Key does not belong to this instance")])
async def test_authenticated_business_refusal_is_safe_definite_failure(status, message):
    server = SyntheticServer()
    server.post_handler = lambda request, payload, envelope, exporter: server.respond(envelope, exporter, {"success": False, "message": message}, status)
    client = server.client()
    with pytest.raises(XXGKamiError) as caught:
        await client.create_card(SID, API_KEY, 7)
    assert not isinstance(caught.value, XXGKamiOutcomeUnknown)
    assert API_KEY not in str(caught.value) and len(server.payloads) == 1
    await client.close()


async def test_warmup_is_read_only_and_uses_each_instances_key(monkeypatch, caplog):
    monkeypatch.setattr(settings, "xxgkami_instances", [XXGKamiInstance("One", SID, API_KEY), XXGKamiInstance("Two", OTHER_SID, OTHER_KEY)])
    server = SyntheticServer()
    provisioner = XXGKamiProvisioner(client=server.client())
    assert provisioner.health()["ok"] is None
    await provisioner.warmup(quiet=True)
    assert provisioner.health()["ok"] is True
    assert server.payloads == [{"instance_id": SID, "api_key": API_KEY}, {"instance_id": OTHER_SID, "api_key": OTHER_KEY}]
    assert all(not r.url.path.endswith("/create_cards") for r in server.calls)
    view = json.dumps(provisioner.health()) + caplog.text
    assert API_KEY not in view and OTHER_KEY not in view
    assert provisioner.health()["admin_ok"] is False
    await provisioner.close()


async def test_unconfigured_warmup_performs_no_external_call(monkeypatch):
    monkeypatch.setattr(settings, "xxgkami_instances", [])
    server = SyntheticServer()
    provisioner = XXGKamiProvisioner(client=server.client())
    await provisioner.warmup(quiet=True)
    assert provisioner.health()["ok"] is False and server.calls == []
    await provisioner.close()


async def test_verify_requires_valid_flag_and_exact_instance():
    server = SyntheticServer()
    server.post_handler = lambda request, payload, envelope, exporter: server.respond(envelope, exporter, {"success": True, "data": {"valid": True, "instance_id": OTHER_SID}})
    client = server.client()
    with pytest.raises(XXGKamiError):
        await client.verify_api_key(SID, API_KEY)
    assert len(server.payloads) == 1
    await client.close()


async def test_provisioner_selects_exact_instance_and_revoke_never_calls_api(monkeypatch):
    monkeypatch.setattr(settings, "xxgkami_instances", [XXGKamiInstance("One", SID, API_KEY)])
    server = SyntheticServer()
    provisioner = XXGKamiProvisioner(client=server.client())
    with pytest.raises(XXGKamiError):
        await provisioner.provision(SID.lower(), 7, "order")
    assert server.calls == []
    result = await provisioner.provision(SID, 7, "buyer#order", username="buyer")
    assert result.software_id == SID and result.remark == "buyer#order"
    count = len(server.calls)
    ok, note = await provisioner.revoke(result)
    assert ok is False and "人工处理" in note and len(server.calls) == count
    await provisioner.close()


@pytest.mark.parametrize("base", ["file:///tmp/foo", "https://u:secret@example.test/api", "https://example.test/api?api_key=secret", "https://example.test/api#secret", "garbage"])
def test_invalid_base_url_does_not_echo_secrets(base):
    with pytest.raises(XXGKamiError) as caught:
        XXGKamiClient(base_url=base)
    assert "secret" not in str(caught.value)


JS_BRIDGE = "\n".join([
    "const fs = require('node:fs');",
    "const hpke = require(process.argv[1]);",
    "const v = JSON.parse(fs.readFileSync(0, 'utf8'));",
    "if (v.mode === 'open') {",
    "  const env = v.envelope;",
    "  const aad = hpke.canonicalAAD('POST', v.path, env.kid, env.rid, env.ts);",
    "  const shared = hpke.kemDecap(Buffer.from(v.sk, 'hex'), hpke.fromB64u(env.enc), Buffer.from(v.pk, 'hex'));",
    "  const ks = hpke.keySchedule(shared, aad);",
    "  const opened = JSON.parse(hpke.gcmOpen(ks.key, ks.baseNonce, aad, hpke.fromB64u(env.ct)).toString('utf8'));",
    "  const keys = hpke.deriveResponseKeys({exporterSecret: ks.exporterSecret}, env.rid);",
    "  const ct = hpke.gcmSeal(keys.key, keys.nonce, hpke.responseAAD(env.rid, 200), Buffer.from(JSON.stringify(v.response)));",
    "  process.stdout.write(JSON.stringify({opened, response: {v: 1, rid: env.rid, ct: hpke.b64u(ct)}}));",
    "} else {",
    "  const out = hpke.sealRequest({recipientPubHex:v.pk, kid:v.kid, method:'POST', path:v.path, rid:v.rid, ts:v.ts, payload:v.payload});",
    "  process.stdout.write(JSON.stringify({envelope:out.envelope, exporter:out.sealer.exporterSecret.toString('hex')}));",
    "}",
])


def test_node_reference_cross_language_both_directions():
    reference = os.getenv("XY_XXGKAMI_HPKE_REFERENCE", "")
    node = shutil.which("node")
    if not node or not reference or not Path(reference).is_file():
        pytest.skip("Set XY_XXGKAMI_HPKE_REFERENCE to the optional Node reference module")
    def run_node(value):
        completed = subprocess.run([node, "-e", JS_BRIDGE, reference], input=json.dumps(value), capture_output=True, text=True, timeout=15, check=True)  # noqa: S603
        return json.loads(completed.stdout)
    payload = {"instance_id": SID, "api_key": API_KEY, "count": 1}
    response = {"success": True, "data": {"cards": [{"card_key": CARD}]}}
    rid = b64u(bytes(range(16)))
    path = "/api/v1/create_cards"
    envelope, exporter = hpke.seal_request(PK.hex(), KID, "POST", path, rid, 1790000000, payload)
    result = run_node({"mode": "open", "envelope": envelope, "path": path, "sk": SK.hex(), "pk": PK.hex(), "response": response})
    assert result["opened"] == payload
    assert json.loads(hpke.open_response(exporter, rid, 200, result["response"])) == response
    result = run_node({"mode": "seal", "pk": PK.hex(), "kid": KID, "path": path, "rid": rid, "ts": 1790000000, "payload": payload})
    envelope = result["envelope"]
    aad = hpke.canonical_aad("POST", path, KID, rid, envelope["ts"])
    key, nonce, exporter = hpke._key_schedule(hpke.kem_decap(SK, decode(envelope["enc"]), PK), aad)
    assert json.loads(AESGCM(key).decrypt(nonce, decode(envelope["ct"]), aad)) == payload
    assert exporter.hex() == result["exporter"]


async def test_hot_reload_keeps_provider_base_and_credentials_in_one_snapshot(monkeypatch):
    monkeypatch.setattr(settings, "xxgkami_api_base", BASE)
    monkeypatch.setattr(settings, "xxgkami_instances", [XXGKamiInstance("Before", SID, API_KEY)])
    old_server = SyntheticServer()
    old = XXGKamiProvisioner()
    old.client._http = httpx.AsyncClient(transport=httpx.MockTransport(old_server.handle))
    monkeypatch.setattr(settings, "xxgkami_api_base", "https://replacement.test/api")
    monkeypatch.setattr(settings, "xxgkami_instances", [XXGKamiInstance("After", SID, OTHER_KEY), XXGKamiInstance("New", OTHER_SID, OTHER_KEY)])
    new_server = SyntheticServer()
    new_server.host = "replacement.test"
    new = XXGKamiProvisioner()
    new.client._http = httpx.AsyncClient(transport=httpx.MockTransport(new_server.handle))
    await old.warmup(quiet=True)
    await old.provision(SID, 7, "old-order-1")
    await old.provision(SID, 7, "old-order-2")
    with pytest.raises(XXGKamiError):
        await old.provision(OTHER_SID, 7, "new-instance-not-in-old-provider")
    assert old.client.base_url == BASE
    assert old.health()["instances"][0]["name"] == "Before"
    assert all(item["api_key"] == API_KEY for item in old_server.payloads)
    assert all(item["instance_id"] == SID for item in old_server.payloads)
    await new.warmup(quiet=True)
    await new.provision(SID, 7, "new-order")
    assert new.client.base_url == "https://replacement.test/api"
    assert new.health()["instances"][0]["name"] == "After"
    assert all(item["api_key"] == OTHER_KEY for item in new_server.payloads)
    assert all(request.url.host == "replacement.test" for request in new_server.calls)
    await old.close()
    await new.close()
