"""小小怪配置/规则管理：所有凭据临时生成，管理器替身不进行网络调用。"""

from __future__ import annotations

import json
import secrets

import httpx
import pytest

from app.config import (
    DEFAULT_XXGKAMI_API_BASE,
    Settings,
    XXGKamiInstance,
    apply_saved_xxgkami_config,
    find_xxgkami_instance,
    parse_xxgkami_instances,
    settings,
)
from app.db import Database
from app.web import create_app

INSTANCE_ID = "TestInstAbCd1234"
SECOND_ID = "OtherInstXYz5678"


class StubManager:
    def __init__(self):
        self.reloads = 0
        self.checks = 0

    async def sync(self):
        pass

    async def stop_all(self):
        pass

    async def reload_xxgkami(self):
        self.reloads += 1

    def xxgkami_health(self):
        return {"ok": None, "error": "", "checked_at": 0.0, "instances": []}

    async def check_xxgkami_health(self):
        self.checks += 1
        return {"ok": True, "error": "", "checked_at": 1.0, "instances": []}


@pytest.fixture()
async def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "")
    monkeypatch.setattr(settings, "admin_allow_remote", False)
    monkeypatch.setattr(settings, "xxgkami_api_base", DEFAULT_XXGKAMI_API_BASE)
    monkeypatch.setattr(settings, "xxgkami_instances", [])
    db = Database(tmp_path / "xxgkami-web.db")
    manager = StubManager()
    app = create_app(db=db, manager=manager)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            yield client, db, manager


def row(instance_id=INSTANCE_ID, name="本地测试实例", api_key=None):
    return {"name": name, "instance_id": instance_id, "api_key": secrets.token_hex(16) if api_key is None else api_key}


def test_instance_environment_parser(monkeypatch):
    first, second = row(), row(INSTANCE_ID.lower(), "小写独立实例")
    parsed = parse_xxgkami_instances(json.dumps([first, second, first, {"instance_id": "bad"}, None]))
    assert [item.instance_id for item in parsed] == [INSTANCE_ID, INSTANCE_ID.lower()]
    assert parsed[0].api_key == first["api_key"]
    assert first["api_key"] not in repr(parsed[0])
    assert parse_xxgkami_instances("broken") == []
    assert parse_xxgkami_instances("{}") == []
    monkeypatch.setenv("XY_XXGKAMI_INSTANCES", json.dumps([first]))
    config = Settings()
    assert config.xxgkami_instances[0].instance_id == INSTANCE_ID
    assert config.xxgkami_ready is True
    monkeypatch.setattr(settings, "xxgkami_instances", parsed[:1])
    assert find_xxgkami_instance(INSTANCE_ID) is parsed[0]
    assert find_xxgkami_instance(INSTANCE_ID.lower()) is None


async def test_config_persist_reload_hidden_and_remove(panel):
    client, db, manager = panel
    first, second = row(), row(SECOND_ID, "第二测试实例")
    response = await client.put("/api/config/xxgkami", json={"instances": [first, second]})
    assert response.status_code == 200
    assert response.json()["reload_ok"] is True
    assert manager.reloads == 1
    saved = await db.get_all_config()
    assert set(saved) == {"xxgkami_config"}
    payload = json.loads(saved["xxgkami_config"])
    assert payload["instances"] == [first, second]
    config_response = await client.get("/api/config")
    config = config_response.json()["xxgkami"]
    assert config["ready"] is True
    assert config["instances"][0] == {
        "name": first["name"], "instance_id": INSTANCE_ID, "software_id": INSTANCE_ID,
        "tail": INSTANCE_ID[-8:], "api_key_set": True,
    }
    for item in (first, second):
        assert item["api_key"] not in config_response.text
        assert item["api_key"] not in response.text
    renamed = row(name="已改名", api_key="")
    assert (await client.put("/api/config/xxgkami", json={"instances": [renamed]})).status_code == 200
    assert settings.xxgkami_instances == [XXGKamiInstance("已改名", INSTANCE_ID, first["api_key"])]
    snapshot = await db.get_all_config()
    settings.xxgkami_instances = []
    apply_saved_xxgkami_config(snapshot)
    assert settings.xxgkami_instances[0].api_key == first["api_key"]
    assert (await client.put("/api/config/xxgkami", json={"instances": []})).status_code == 200
    assert settings.xxgkami_instances == []
    assert (await client.get("/api/config")).json()["xxgkami"]["ready"] is False


async def test_empty_key_never_crosses_instance_id(panel):
    client, db, manager = panel
    first = row()
    await client.put("/api/config/xxgkami", json={"instances": [first]})
    before = await db.get_all_config()
    for changed in (SECOND_ID, INSTANCE_ID.lower()):
        response = await client.put("/api/config/xxgkami", json={"instances": [row(changed, api_key="")]})
        assert response.status_code == 400
        assert first["api_key"] not in response.text
        assert await db.get_all_config() == before
        assert settings.xxgkami_instances[0].instance_id == INSTANCE_ID
    assert manager.reloads == 1


@pytest.mark.parametrize("kind", ["bad_id", "bad_key", "duplicate_id", "duplicate_name", "empty_name", "base"])
async def test_invalid_full_config_has_zero_writes(panel, kind):
    client, db, manager = panel
    first = row()
    await client.put("/api/config/xxgkami", json={"instances": [first]})
    before = await db.get_all_config()
    payload = {"instances": [row(name="新名字", api_key=""), row(SECOND_ID, "另一个")]}
    if kind == "bad_id":
        payload["instances"][1]["instance_id"] = "invalid"
    elif kind == "bad_key":
        payload["instances"][1]["api_key"] = "wrong-test-format"
    elif kind == "duplicate_id":
        payload["instances"][1]["instance_id"] = INSTANCE_ID
    elif kind == "duplicate_name":
        payload["instances"][1]["name"] = "新名字"
    elif kind == "empty_name":
        payload["instances"][1]["name"] = "  "
    else:
        payload["api_base"] = "https://user:password@example.invalid/api"
    response = await client.put("/api/config/xxgkami", json=payload)
    assert response.status_code == 400
    assert await db.get_all_config() == before
    assert settings.xxgkami_instances[0].name == first["name"]
    assert manager.reloads == 1
    assert first["api_key"] not in response.text


async def test_write_failure_does_not_change_runtime(panel, monkeypatch):
    client, db, manager = panel
    first = row()
    await client.put("/api/config/xxgkami", json={"instances": [first]})
    before = await db.get_all_config()
    async def refuse_write(*args):
        raise OSError("test refused write")
    monkeypatch.setattr(db, "set_config", refuse_write)
    with pytest.raises(OSError):
        await client.put("/api/config/xxgkami", json={"instances": [row(SECOND_ID)]})
    assert await db.get_all_config() == before
    assert settings.xxgkami_instances[0].instance_id == INSTANCE_ID
    assert manager.reloads == 1


async def test_check_endpoint_is_explicit(panel):
    client, _, manager = panel
    await client.get("/api/config")
    assert manager.checks == 0
    response = await client.post("/api/xxgkami/check")
    assert response.status_code == 200 and response.json()["ok"] is True
    assert manager.checks == 1


@pytest.mark.parametrize("duration_mode,extra", [
    ("fixed", {"fixed_days": 0}),
    ("fixed", {"fixed_days": 365}),
    ("per_amount", {"days_per_cny": 2.5}),
    ("tiers", {"price_tiers": [{"sku_id": "test-sku", "label": "年卡", "price": 10, "days": 365}]}),
])
async def test_rule_crud_roundtrip(panel, duration_mode, extra):
    client, _, _ = panel
    body = {"name": "小小怪测试规则", "mode": "xxgkami", "software_id": INSTANCE_ID,
            "content": "{card} {days}", "duration_mode": duration_mode, **extra}
    response = await client.post("/api/rules", json=body)
    assert response.status_code == 200
    rule_id = response.json()["id"]
    rules = (await client.get("/api/rules")).json()
    assert rules[0]["mode"] == "xxgkami"
    assert rules[0]["software_id"] == INSTANCE_ID
    assert rules[0]["duration_mode"] == duration_mode
    body["name"] = "改名后的规则"
    assert (await client.put(f"/api/rules/{rule_id}", json=body)).status_code == 200
    assert (await client.get("/api/rules")).json()[0]["name"] == body["name"]
    assert (await client.delete(f"/api/rules/{rule_id}")).status_code == 200
    assert (await client.get("/api/rules")).json() == []


@pytest.mark.parametrize("extra", [
    {"fixed_days": 366},
    {"fixed_days": -1},
    {"duration_mode": "per_amount", "days_per_cny": 366},
    {"duration_mode": "tiers", "price_tiers": [{"price": 10, "days": 366}]},
    {"software_id": "invalid"},
])
async def test_rule_invalid_durations_do_not_write(panel, extra):
    client, _, _ = panel
    body = {"name": "限制测试", "mode": "xxgkami", "software_id": INSTANCE_ID, **extra}
    assert (await client.post("/api/rules", json=body)).status_code == 422
    assert (await client.get("/api/rules")).json() == []


async def test_upstream_duration_range_is_unchanged(panel):
    client, _, _ = panel
    response = await client.post("/api/rules", json={
        "name": "旧方式保留", "mode": "upstream", "fixed_days": 36500,
        "price_tiers": [{"price": 10, "days": 36500}],
    })
    assert response.status_code == 200
    assert (await client.get("/api/rules")).json()[0]["fixed_days"] == 36500


async def test_saved_config_loads_on_startup(tmp_path, monkeypatch):
    for name in ("admin_token", "xxgkami_api_base"):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "xxgkami_instances", [])
    database = Database(tmp_path / "restart.db")
    await database.init()
    original = row()
    await database.set_config("xxgkami_config", json.dumps({
        "api_base": "https://local-test.example.invalid/api", "instances": [original],
    }))
    app = create_app(db=database, manager=StubManager())
    async with app.router.lifespan_context(app):
        assert settings.xxgkami_api_base == "https://local-test.example.invalid/api"
        assert settings.xxgkami_instances[0].api_key == original["api_key"]


async def test_index_exposes_xxgkami_controls(panel):
    client, _, _ = panel
    page = (await client.get("/")).text
    assert 'value="xxgkami"' in page
    assert 'id="xxgkami-instances"' in page
    assert 'xxgkami_unknown' in page

async def test_validation_errors_never_echo_api_keys(panel):
    client, db, _ = panel
    items = [row(name=f"实例{index}") for index in range(21)]
    response = await client.put("/api/config/xxgkami", json={"instances": items})
    assert response.status_code == 422
    assert all(item["api_key"] not in response.text for item in items)
    assert await db.get_all_config() == {}


async def test_case_distinct_instances_require_and_keep_own_key(panel):
    client, _, _ = panel
    first, lower = row(), row(INSTANCE_ID.lower(), "小写实例")
    assert (await client.put("/api/config/xxgkami", json={"instances": [first, lower]})).status_code == 200
    blank = [{**first, "api_key": ""}, {**lower, "api_key": ""}]
    assert (await client.put("/api/config/xxgkami", json={"instances": blank})).status_code == 200
    assert {item.instance_id: item.api_key for item in settings.xxgkami_instances} == {
        first["instance_id"]: first["api_key"], lower["instance_id"]: lower["api_key"],
    }
