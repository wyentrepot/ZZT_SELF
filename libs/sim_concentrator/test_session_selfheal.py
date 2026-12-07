"""simcon 会话句柄自愈（REQS-0051）。

为什么钉这个
------------
2026-12-07 实测（cco-创耀sdk 报）：烧录 CCO 期间串口桥把口重建过，pts 从
``/dev/pts/4`` 换成别的号，工作台手里的 simcon 会话**仍指向旧 pts**。症状分两种：

1. 会话状态看着正常，一写就 ``[Errno 5] Input/output error``；
2. 连续 EIO 之后软链直接消失，再 open 报 ``ENOENT``。

当时的处置是「人工 ``wb simcon close`` 再打开」，用例整轮 blocked。REQS-0046
已经把「句柄指向旧设备」判出来并写进 ``handle_state``，但判出来之后**只报错、
不修复**——REQS-0051 要的是自愈：谁再用这个口，它就自己跟上新的 pts。

本文件钉住三条：
- 别处重建口后，下一次 step 自己重建会话（不抛错、不换 session 语义）；
- 软链短暂消失（ENOENT）后，下一次 step 也能重建；
- 通道其实还好（句柄仍指向当前设备）时**不要**乱重建，避免把正常会话拆掉。
"""

from __future__ import annotations

import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import sim_concentrator.api as simcon_api  # noqa: E402
from sim_concentrator.api import create_simcon_app  # noqa: E402


class _FakeSer:
    def __init__(self, is_open: bool = True) -> None:
        self.is_open = is_open


class RebuildableIO:
    """假串口：能扮演「句柄指向旧设备」和「软链断了」两种病态。

    与 :class:`test_frame_journal_api.FakeSerialIO` 同接口，多出 ``handle_state``
    与可控的 ``stale_reason`` —— 真 ``SerialIO`` 的 ``handle_state`` 依赖真实
    ``/run/hplc/serial`` 软链，单元测试里用它构造不了两种病态。
    """

    def __init__(self, **kwargs):
        self.port = kwargs["port"]
        self.port_identity = kwargs.get("port_identity")
        self.baudrate = kwargs.get("baudrate")
        self.bytesize = kwargs.get("bytesize")
        self.parity = kwargs.get("parity")
        self.stopbits = kwargs.get("stopbits")
        self.journal = kwargs.get("journal")
        self.sent = []
        self._rx = []
        self._open = False
        #: "" = 健康；"stale"/"closed" = 病态
        self.stale_reason = ""

    # -- 生命周期 --
    def open(self):
        self._open = True
        self.stale_reason = ""

    def close(self):
        self._open = False

    def is_open(self):
        return self._open

    def handle_state(self):
        if not self._open:
            return {"state": "closed", "detail": "串口未打开"}
        if self.stale_reason == "stale":
            return {"state": "stale",
                    "detail": "句柄指向旧设备（打开时 /dev/pts/4，现在软链指向 /dev/pts/631）"}
        if self.stale_reason == "enoent":
            return {"state": "stale",
                    "detail": "软链 %s 已断（端口被拆除或重建中）" % self.port}
        return {"state": "ok", "detail": "句柄指向当前设备"}

    # -- 数据面 --
    def pending_frames(self):
        return len(self._rx)

    def send_frame(self, raw):
        if self.stale_reason == "stale":
            raise OSError(5, "Input/output error")
        raw = bytes(raw)
        self.sent.append(raw)
        if self.journal is not None:
            self.journal.append("tx", raw)
        return len(raw)

    def recv_frame(self, timeout=None):
        if self._rx:
            return self._rx.pop(0)
        time.sleep(0.01)
        return None

    def rx_history(self):
        return list(self._rx)


@pytest.fixture
def env(monkeypatch, tmp_path):
    captured = {"ios": []}

    class RecordingIO(RebuildableIO):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured["io"] = self
            captured["ios"].append(self)

    monkeypatch.setattr(simcon_api, "SerialIO", RecordingIO)
    client = TestClient(create_simcon_app(journal_dir=tmp_path))
    return {"client": client, "captured": captured}


def _step(env):
    return env["client"].post(
        "/api/simcon/step", json={"send": {"afn": "00", "fn": 1, "params": {}}})


def test_rebuilds_when_handle_points_to_old_device(env):
    """别处重建口后（句柄指向旧 pts），下一次 step 自己重建，不抛 EIO。"""

    assert _step(env).status_code == 200
    first = env["captured"]["io"]
    first.stale_reason = "stale"          # 桥重建过，旧句柄失效

    r = _step(env)
    assert r.status_code == 200, r.text
    # 重建过：新对象、旧对象已关
    assert env["captured"]["io"] is not first
    assert not first.is_open()
    assert len(env["captured"]["ios"]) == 2


def test_rebuilds_when_link_vanished(env):
    """软链消失（ENOENT）后，下一次 step 也能重建。"""

    assert _step(env).status_code == 200
    first = env["captured"]["io"]
    first.stale_reason = "enoent"

    r = _step(env)
    assert r.status_code == 200, r.text
    assert env["captured"]["io"] is not first


def test_does_not_rebuild_healthy_session(env):
    """通道健康时不能乱重建：正常会话被拆掉会让 pts 反复变号。"""

    assert _step(env).status_code == 200
    first = env["captured"]["io"]

    assert _step(env).status_code == 200
    assert _step(env).status_code == 200
    assert env["captured"]["io"] is first
    assert len(env["captured"]["ios"]) == 1


def test_handle_status_reflects_stale(env):
    """诊断端点仍要如实报 stale（自愈是执行路径的事，不改诊断口径）。"""

    assert _step(env).status_code == 200
    env["captured"]["io"].stale_reason = "stale"
    body = env["client"].get("/api/simcon/status").json()
    assert body["handle"]["state"] == "stale"


def test_open_retries_when_device_missing(monkeypatch, tmp_path):
    """软链正在重建时打开报 ENOENT，应当短退避重试，而不是直接把错抛给调用方。"""

    attempts = {"n": 0}

    class FlakyIO(RebuildableIO):
        def open(self):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise FileNotFoundError(2, "No such file or directory",
                                        "/run/hplc/serial/simcon")
            self._open = True

    monkeypatch.setattr(simcon_api, "SerialIO", FlakyIO)
    monkeypatch.setattr(simcon_api, "_OPEN_RETRY_DELAY_S", 0.0)
    client = TestClient(create_simcon_app(journal_dir=tmp_path))

    r = client.post("/api/simcon/step", json={"send": {"afn": "00", "fn": 1, "params": {}}})
    assert r.status_code == 200, r.text
    assert attempts["n"] == 3
