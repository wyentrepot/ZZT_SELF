"""台架设备口常驻测试（全 fake：不碰真实串口）。

钉住三件事（对应 2026-12-02 用户口径）：
- 启动后会把设备口打开，供 STA 上电扫表 / CCO 上电锁档位；
- 用户主动关掉后不再自动重开（尊重人的决定）；
- 打开失败只记原因，不抛异常、不影响工作台启动。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _load():
    here = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("bench_keepalive", here / "bench_keepalive.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


class FakeState:
    """最小 app.state：记录开/关调用。"""

    def __init__(self, fail_on: set[str] | None = None):
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.fail_on = fail_on or set()
        self._simeter_open = False
        self._simcon_port = ""

    # simeter
    def simeter_status(self):
        return {"serial": {"open": self._simeter_open}}

    def simeter_open_mapping(self, mapping_id: str):
        if "simeter" in self.fail_on:
            raise RuntimeError("COM20 已被占用")
        self._simeter_open = True
        self.opened.append(mapping_id)

    def simeter_close(self):
        self._simeter_open = False
        self.closed.append("simeter")

    # simcon
    def simcon_current_port(self):
        return self._simcon_port

    def simcon_open_io(self, resolved):
        if "simcon" in self.fail_on:
            raise RuntimeError("COM4 已被占用")
        self._simcon_port = resolved.get("mapping_id") or ""
        self.opened.append(resolved.get("mapping_id") or "")

    def simcon_close_io(self):
        self._simcon_port = ""
        self.closed.append("simcon")


@pytest.fixture()
def app():
    a = FastAPI()
    a.state = FakeState()
    return a


def _run_now(app):
    """直接构造并同步跑完一轮（不经 install，避免多起线程）。"""
    ka = mod.BenchKeepalive(app)
    app.state.bench_keepalive = ka
    ka.start(ports=mod.KEEPALIVE_PORTS, delay_s=0)
    return ka


def test_install_opens_all_bench_ports(app):
    ka = _run_now(app)
    import time
    for _ in range(50):
        if len(ka.results) >= len(mod.KEEPALIVE_PORTS):
            break
        time.sleep(0.05)
    snap = ka.snapshot()
    opened = {p["port"] for p in snap["ports"] if p["opened"]}
    assert opened == set(mod.KEEPALIVE_PORTS), snap
    assert set(app.state.opened) == set(mod.KEEPALIVE_PORTS)


def test_open_failure_is_recorded_not_raised():
    a = FastAPI()
    a.state = FakeState(fail_on={"simeter"})
    ka = mod.BenchKeepalive(a)
    ka.start(ports=mod.KEEPALIVE_PORTS, delay_s=0)
    import time
    for _ in range(50):
        if len(ka.results) >= len(mod.KEEPALIVE_PORTS):
            break
        time.sleep(0.05)
    snap = ka.snapshot()
    by_port = {p["port"]: p for p in snap["ports"]}
    assert by_port["simeter"]["opened"] is False
    assert "占用" in by_port["simeter"]["reason"]
    assert by_port["simcon"]["opened"] is True       # 一个失败不影响另一个


def test_user_closed_port_not_reopened():
    """用户主动关掉后，本进程内不再自动重开。"""
    a = FastAPI()
    a.state = FakeState()
    ka = mod.BenchKeepalive(a)
    ka.mark_user_closed("simeter")
    ka.start(ports=mod.KEEPALIVE_PORTS, delay_s=0)
    import time
    for _ in range(50):
        if len(ka.results) >= len(mod.KEEPALIVE_PORTS):
            break
        time.sleep(0.05)
    assert "simeter" not in a.state.opened     # 没有被自动打开
    assert "simcon" in a.state.opened
    snap = ka.snapshot()
    assert "simeter" in snap["user_closed"]


def test_api_reports_state_and_allows_manual_close(app):
    ka = _run_now(app)
    import time
    for _ in range(50):
        if len(ka.results) >= len(mod.KEEPALIVE_PORTS):
            break
        time.sleep(0.05)
    app.include_router(mod.create_bench_keepalive_router(lambda: ka))
    c = TestClient(app)

    body = c.get("/api/bench-keepalive").json()
    assert body["enabled"] is True
    assert len(body["ports"]) >= 1

    r = c.post("/api/bench-keepalive/simeter/close")
    assert r.status_code == 200, r.text
    assert "simeter" in app.state.closed
    body = c.get("/api/bench-keepalive").json()
    assert "simeter" in body["user_closed"]


def test_api_unknown_port_404(app):
    ka = _run_now(app)
    app.include_router(mod.create_bench_keepalive_router(lambda: ka))
    c = TestClient(app)
    assert c.post("/api/bench-keepalive/nope/close").status_code == 404


# --------------------------------------------------------------------------- #
# 持续保活（2026-12-04）：口被关掉要补开，用户关掉的不补
# --------------------------------------------------------------------------- #


def _wait(pred, timeout=2.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_reopens_port_after_it_gets_closed():
    """用例跑完会把口关掉——常驻必须发现并补开，而不是只开启动那一次。

    这是 2026-12-04 的真实缺口：启动记录写 opened=true，实际
    ``/api/simcon/status`` 是 open=false，之后再也不补，下次跑用例又从头折腾。
    """
    a = FastAPI()
    a.state = FakeState()
    ka = mod.BenchKeepalive(a)
    ka.start(ports=mod.KEEPALIVE_PORTS, delay_s=0, interval_s=0.05)
    assert _wait(lambda: a.state._simeter_open and a.state._simcon_port)

    # 模拟用例跑完把手机关掉了
    a.state.simeter_close()
    a.state.simcon_close_io()
    assert a.state._simeter_open is False and a.state._simcon_port == ""

    # 常驻应当自己补开回来
    assert _wait(lambda: a.state._simeter_open and bool(a.state._simcon_port),
                 timeout=3.0), "口被关掉后没有被补开"
    assert ka.reopened_rounds >= 1
    assert ka.snapshot()["reopened_rounds"] >= 1


def test_does_not_reopen_port_user_closed():
    """用户主动关掉的口，保活循环绝不能抢回来（尊重人的决定）。"""
    a = FastAPI()
    a.state = FakeState()
    ka = mod.BenchKeepalive(a)
    ka.start(ports=mod.KEEPALIVE_PORTS, delay_s=0, interval_s=0.05)
    assert _wait(lambda: a.state._simeter_open)

    ka.mark_user_closed("simeter")
    a.state.simeter_close()
    import time
    time.sleep(0.4)   # 留几个保活周期
    assert a.state._simeter_open is False, "用户关掉的口被自动重开了"
    assert "simeter" in ka.snapshot()["user_closed"]
