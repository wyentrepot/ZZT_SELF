# -*- coding: utf-8 -*-
"""serial_agent_win.py 的用例：假串口 + 真 socket，不需要 Windows、不碰真 COM。"""
from __future__ import annotations

import importlib.util
import json
import socket
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("serial_agent_win",
                                              HERE.parent / "agent" / "serial_agent_win.py")
agent_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_mod)


class FakeSerial:
    def __init__(self, params, pending=b"", fail: Exception | None = None):
        self.params = params
        self.pending = bytearray(pending)
        self.written = bytearray()
        self.closed = False
        self.flushes = 0
        if fail:
            raise fail

    def read(self, size=1):
        if self.pending:
            chunk = bytes(self.pending[:size])
            del self.pending[:size]
            return chunk
        time.sleep(0.01)
        return b""

    def write(self, data):
        self.written += data
        return len(data)

    def flush(self):
        self.flushes += 1

    def close(self):
        self.closed = True


class Lister:
    def __init__(self, coms):
        self.coms = coms

    def __call__(self):
        return [{"com": com, "device": "fake (%s)" % com} for com in self.coms]


class Opener:
    """记录每次打开的参数，可以制造失败。"""

    def __init__(self, pending=b"", fail: Exception | None = None):
        self.pending = pending
        self.fail = fail
        self.calls = []
        self.objects = []

    def __call__(self, com, params):
        self.calls.append((com, dict(params)))
        obj = FakeSerial(params, self.pending, self.fail)
        self.objects.append(obj)
        return obj


def make_agent(tmp_path, coms=("COM12", "COM18"), opener=None):
    listen = socket.socket()
    listen.bind(("127.0.0.1", 0))
    listen.listen(1)
    listen.settimeout(3)
    port = listen.getsockname()[1]

    def connector(host, data_port):
        assert host == "127.0.0.1"
        sock = socket.create_connection(("127.0.0.1", data_port), timeout=3)
        sock.settimeout(3)
        return sock

    ag = agent_mod.SerialAgent(str(tmp_path), opener=opener or Opener(),
                               lister=Lister(coms), connector=connector)
    return ag, listen, port


def wait_for(fn, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.02)
    return fn()


def test_ports_view_merges_present_owner_and_blocked(tmp_path):
    ag, _listen, port = make_agent(tmp_path, coms=("COM12", "COM18"))
    ag.blocked = {"COM8": {"reason": "给诊断", "blocked_at": "x", "by": "dashboard"}}
    view = ag.ports()
    by_com = {p["com"]: p for p in view["ports"]}
    assert by_com["COM12"]["present"] is True
    assert by_com["COM12"]["owner"] is None
    assert by_com["COM8"]["present"] is False       # 禁用表里的口也要列出来
    assert by_com["COM8"]["blocked"] is True
    assert view["blocked"] == ["COM8"]
    assert view["contract_version"] == 1


def test_open_pumps_both_directions(tmp_path):
    opener = Opener(pending=b"beacon\r\n")
    ag, listen, port = make_agent(tmp_path, opener=opener)
    body = {"com": "COM12", "baudrate": 115200, "bytesize": 8, "parity": "N",
            "stopbits": 1, "data_port": port, "port_id": "cco-main"}
    out = ag.open(body)
    assert out["handle"].startswith("h-")
    conn, _ = listen.accept()

    # COM -> TCP
    data = wait_for(lambda: _recv(conn))
    assert data == b"beacon\r\n"

    # TCP -> COM
    conn.sendall(b"reboot\r\n")
    written = wait_for(lambda: bytes(opener.objects[0].written) or None)
    assert written == b"reboot\r\n"

    # 持有表
    view = ag.handles_view()["handles"]
    assert len(view) == 1 and view[0]["com"] == "COM12"
    assert view[0]["port_id"] == "cco-main"
    assert view[0]["rx_bytes"] >= 8

    ag.close(out["handle"])
    assert opener.objects[0].closed is True
    assert ag.handles_view()["handles"] == []


def _recv(conn, size=4096):
    try:
        conn.settimeout(0.5)
        return conn.recv(size)
    except socket.timeout:
        return b""


def test_open_blocked_com(tmp_path):
    ag, _listen, port = make_agent(tmp_path)
    ag.blocked = {"COM12": {"reason": "人工释放", "blocked_at": "x", "by": "dashboard"}}
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.open({"com": "COM12", "data_port": port})
    assert exc.value.code == "COM_BLOCKED"
    assert exc.value.http == 409


def test_open_busy_when_already_held(tmp_path):
    ag, listen, port = make_agent(tmp_path)
    ag.open({"com": "COM12", "data_port": port})
    listen.accept()
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.open({"com": "COM12", "data_port": port})
    assert exc.value.code == "COM_BUSY"


def test_open_absent_com(tmp_path):
    ag, _listen, port = make_agent(tmp_path, coms=("COM18",))
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.open({"com": "COM12", "data_port": port})
    assert exc.value.code == "COM_ABSENT"


def test_open_pyserial_permission_becomes_busy(tmp_path):
    opener = Opener(fail=PermissionError(13, "拒绝访问。"))
    ag, _listen, port = make_agent(tmp_path, opener=opener)
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.open({"com": "COM12", "data_port": port})
    assert exc.value.code == "COM_BUSY"


def test_baud_reopens_com_only(tmp_path):
    opener = Opener()
    ag, listen, port = make_agent(tmp_path, opener=opener)
    handle = ag.open({"com": "COM12", "data_port": port})["handle"]
    listen.accept()
    out = ag.baud(handle, {"baudrate": 921600, "bytesize": 8, "parity": "N", "stopbits": 1})
    assert out["baudrate"] == 921600
    assert opener.calls[-1][1]["baudrate"] == 921600
    assert opener.objects[0].closed is True
    assert len(opener.objects) == 2


def test_baud_unknown_handle(tmp_path):
    ag, _listen, _port = make_agent(tmp_path)
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.baud("h-nope", {"baudrate": 9600})
    assert exc.value.code == "HANDLE_INVALID"


def test_write_failure_reopens_com_in_place(tmp_path):
    """写串口失败 → 泵就地重开 COM 继续跑，而不是静默死半条通路。"""
    class FlakyThenGood:
        def __init__(self):
            self.serials = []

        def __call__(self, com, params):
            n = len(self.serials)
            if n == 0:
                self.serials.append(_BrokenSerial())
            else:
                self.serials.append(FakeSerial(params))
            return self.serials[-1]

    class _BrokenSerial:
        def read(self, size=1):
            time.sleep(0.01)
            return b""

        def write(self, data):
            raise OSError("模拟设备拒收")

        def flush(self):
            pass

        def close(self):
            pass

    opener = FlakyThenGood()
    ag, listen, port = make_agent(tmp_path, opener=opener)
    body = {"com": "COM12", "baudrate": 115200, "bytesize": 8, "parity": "N",
            "stopbits": 1, "data_port": port, "port_id": "usb-ec"}
    handle = ag.open(body)["handle"]
    conn, _ = listen.accept()
    conn.sendall(b"probe1\r\n")  # 打在坏句柄上：丢帧（TCP 已消费），触发自检重开
    reopened = wait_for(lambda: ag.handles[handle].reopen_count >= 1 or None)
    assert reopened
    conn.sendall(b"probe2\r\n")  # 重开后新帧走新句柄
    ok = wait_for(lambda: bytes(opener.serials[1].written) or None)
    handle_obj = ag.handles[handle]
    assert handle_obj.reopen_count >= 1
    assert ok == b"probe2\r\n"
    ag.close(handle)


def test_block_closes_handle_and_persists(tmp_path):
    ag, listen, port = make_agent(tmp_path)
    handle = ag.open({"com": "COM12", "data_port": port})["handle"]
    listen.accept()
    out = ag.block({"com": "COM12", "reason": "给海思诊断"})
    assert out["closed_handle"] == handle
    assert ag.handles_view()["handles"] == []

    on_disk = json.loads((tmp_path / "blocked.json").read_text(encoding="utf-8"))
    assert "COM12" in on_disk["blocked"]
    assert on_disk["blocked"]["COM12"]["reason"] == "给海思诊断"

    # 重启宿主后仍然禁用
    again = agent_mod.SerialAgent(str(tmp_path), opener=Opener(), lister=Lister(("COM12",)))
    assert "COM12" in again.blocked


def test_unblock_allows_open_again(tmp_path):
    ag, listen, port = make_agent(tmp_path)
    ag.block({"com": "COM12", "reason": "x"})
    ag.unblock({"com": "COM12"})
    out = ag.open({"com": "COM12", "data_port": port})
    listen.accept()
    assert out["handle"]
    assert json.loads((tmp_path / "blocked.json").read_text(encoding="utf-8"))["blocked"] == {}


def test_dispatch_permissions_and_envelope(tmp_path):
    ag, listen, port = make_agent(tmp_path)
    status, payload = agent_mod.dispatch(ag, "POST", "/api/v1/agent/block",
                                         {"com": "COM12"}, "172.25.1.169")
    assert status == 403
    assert payload["error"]["code"] == "FORBIDDEN"

    status, payload = agent_mod.dispatch(ag, "POST", "/api/v1/agent/block",
                                         {"com": "COM12"}, "127.0.0.1")
    assert status == 200 and payload["blocked"] is True

    status, payload = agent_mod.dispatch(ag, "POST", "/api/v1/agent/unblock",
                                         {"com": "COM12"}, "::1")
    assert status == 200 and payload["blocked"] is False

    status, payload = agent_mod.dispatch(ag, "GET", "/api/v1/agent/ports", None, "")
    assert status == 200 and "ports" in payload

    status, payload = agent_mod.dispatch(ag, "POST", "/api/v1/agent/handles/h-x/close",
                                         {}, "127.0.0.1")
    assert status == 200 and payload["closed"] is False   # close 幂等

    status, payload = agent_mod.dispatch(ag, "GET", "/api/v1/agent/nope", None, "")
    assert status == 400 and payload["error"]["code"] == "BAD_PARAMS"


def test_open_rejects_foreign_data_host(tmp_path):
    ag, _listen, port = make_agent(tmp_path)
    with pytest.raises(agent_mod.AgentError) as exc:
        ag.open({"com": "COM12", "data_port": port, "data_host": "10.0.0.5"})
    assert exc.value.code == "BAD_PARAMS"
