"""模拟电表串口配置接口测试（全 fake：tmp 配置文件，不碰真实串口、不启桥）。

覆盖口径（对应 2026-12-02 需求：换线/换口要能在页面上改）：
- GET 首屏必须带回当前值 + 默认值 + 常用波特率，页面不用自己猜；
- PUT 同时落桥配置与工作台映射，且各自先备份；
- COM 冲突要拒绝（同一个 COM 不能挂两个口），非法值一个字节都不写；
- 映射侧 parity 恒为 N（PTY 不接受 PARENB），物理校验位只落桥配置。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _load_module():
    here = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("simeter_port_api", here / "simeter_port_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()


BRIDGE_CONFIG = {
    "version": 1,
    "wsl": {"link_dir": "/run/hplc/serial", "status_file": "/run/hplc/serial/status.json"},
    "ports": [
        {"id": "cco-main", "label": "CCO", "windows_com": "COM12", "tcp_port": 8819,
         "control_port": 9819, "baudrate": 115200, "bytesize": 8, "parity": "N",
         "stopbits": 1, "enabled": True, "bench": True},
        {"id": "simeter", "label": "模拟电表", "windows_com": "COM20", "tcp_port": 8814,
         "control_port": 9814, "baudrate": 9600, "bytesize": 8, "parity": "E",
         "stopbits": 1, "enabled": True, "bench": True},
    ],
}

MAPPING_CONFIG = {
    "version": 1,
    "ports": [
        {"id": "cco-main", "windows_com": "COM12", "linux_device": "/run/hplc/serial/cco-main",
         "label": "CCO 模块", "usage": "module_log", "module": "cco",
         "baudrate": 115200, "parity": "N", "bytesize": 8, "stopbits": 1, "enabled": True},
        {"id": "simeter", "windows_com": "COM20", "linux_device": "/run/hplc/serial/simeter",
         "label": "模拟电表", "usage": "", "module": "",
         "baudrate": 9600, "parity": "N", "bytesize": 8, "stopbits": 1, "enabled": True},
    ],
}


@pytest.fixture()
def cfg(tmp_path):
    bridge = tmp_path / "serial_bridge.json"
    mapping = tmp_path / "serial_ports.json"
    bridge.write_text(json.dumps(BRIDGE_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    mapping.write_text(json.dumps(MAPPING_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    return bridge, mapping


@pytest.fixture()
def client(cfg):
    bridge, mapping = cfg
    app = FastAPI()
    app.include_router(mod.create_simeter_port_router(
        bridge_config_path=bridge, mapping_config_path=mapping))
    return TestClient(app)


def _port(path: Path, port_id: str) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return next(p for p in payload["ports"] if p["id"] == port_id)


def test_get_returns_current_values_and_defaults(client):
    body = client.get("/api/simeter-port").json()
    assert body["port_id"] == "simeter"
    assert body["windows_com"] == "COM20"
    assert body["baudrate"] == 9600
    assert body["parity"] == "E"
    assert body["source"] == "bridge"
    assert body["bridge_configured"] is True
    assert body["mapping_configured"] is True
    # 首屏要有默认值兜底，页面不靠自己猜
    assert body["defaults"]["baudrate"] > 0
    assert 2400 in body["common_baudrates"]


def test_get_falls_back_to_mapping_then_defaults(cfg):
    bridge, mapping = cfg
    payload = json.loads(bridge.read_text(encoding="utf-8"))
    payload["ports"] = [p for p in payload["ports"] if p["id"] != "simeter"]
    bridge.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    app = FastAPI()
    app.include_router(mod.create_simeter_port_router(
        bridge_config_path=bridge, mapping_config_path=mapping))
    body = TestClient(app).get("/api/simeter-port").json()
    assert body["bridge_configured"] is False
    assert body["source"] == "mapping"       # 退回映射文件
    assert body["windows_com"] == "COM20"


def test_put_updates_both_files_and_backs_up(client, cfg):
    bridge, mapping = cfg
    resp = client.put("/api/simeter-port", json={"windows_com": "COM27", "baudrate": 2400})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["saved"] is True
    assert set(body["changed"]) == {"windows_com", "baudrate"}

    # 桥配置：COM 与波特率都改了，其它口原样不动
    sm = _port(bridge, "simeter")
    assert sm["windows_com"] == "COM27"
    assert sm["baudrate"] == 2400
    assert _port(bridge, "cco-main")["windows_com"] == "COM12"
    # 备份文件存在，内容是改之前的样子
    backup = Path(body["bridge_backup"])
    assert backup.exists()
    assert json.loads(backup.read_text(encoding="utf-8"))["ports"][1]["windows_com"] == "COM20"

    # 工作台映射：COM 与波特率同步；parity 必须仍为 N（PTY 不接受 PARENB）
    mp = _port(mapping, "simeter")
    assert mp["windows_com"] == "COM27"
    assert mp["baudrate"] == 2400
    assert mp["parity"] == "N"
    assert Path(body["mapping_backup"]).exists()


def test_put_rejects_com_used_by_another_port(client, cfg):
    bridge, _mapping = cfg
    before = bridge.read_text(encoding="utf-8")
    resp = client.put("/api/simeter-port", json={"windows_com": "COM12"})  # cco-main 占着
    assert resp.status_code == 409
    assert "COM12" in resp.json()["detail"]
    # 被拒绝时一个字节都不许写
    assert bridge.read_text(encoding="utf-8") == before


def test_put_rejects_invalid_values_without_writing(client, cfg):
    bridge, _mapping = cfg
    before = bridge.read_text(encoding="utf-8")
    for bad in ({"windows_com": "ttyUSB0"}, {"baudrate": 1}, {"parity": "X"}, {"bytesize": 9}):
        resp = client.put("/api/simeter-port", json=bad)
        assert resp.status_code == 422, (bad, resp.text)
    assert bridge.read_text(encoding="utf-8") == before


def test_put_without_any_field_is_rejected(client):
    resp = client.put("/api/simeter-port", json={})
    assert resp.status_code == 422


def test_parity_only_changes_bridge_not_mapping(client, cfg):
    """物理校验位只落在桥侧：映射侧 parity 必须保持 N。"""
    bridge, mapping = cfg
    resp = client.put("/api/simeter-port", json={"parity": "N"})
    assert resp.status_code == 200, resp.text
    assert _port(bridge, "simeter")["parity"] == "N"
    assert _port(mapping, "simeter")["parity"] == "N"


def test_missing_bridge_port_is_reported_not_created(cfg):
    bridge, mapping = cfg
    payload = json.loads(bridge.read_text(encoding="utf-8"))
    payload["ports"] = [p for p in payload["ports"] if p["id"] != "simeter"]
    bridge.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    app = FastAPI()
    app.include_router(mod.create_simeter_port_router(
        bridge_config_path=bridge, mapping_config_path=mapping))
    resp = TestClient(app).put("/api/simeter-port", json={"baudrate": 2400})
    assert resp.status_code == 409
    assert "simeter" in resp.json()["detail"]
