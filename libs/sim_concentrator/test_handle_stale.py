"""通道假死自检（REQS-0046 需求点 3）：句柄指向旧 pts 时必须在跑用例**之前**报出来。

为什么钉这个
------------
2026-12-03 实测两次撞同一个坑：串口桥把端口重建过，工作台仍握着重建前的旧句柄。
桥侧 ``state=streaming``、``client_connected=true``，一切看着正常；工作台一写就
``[Errno 5] Input/output error``，而**同一时刻**手工往软链写一帧，CCO 立刻应答。
用例把它报成 blocked，看起来像「用例坏了」。

所以「打开着」不能等于「还连着」：必须比对「我打开时指向哪个设备」与「软链现在
指向哪个设备」。本文件钉住四种情形，防止这个判断被后来的改动改回「看布尔值」。
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from sim_concentrator.serial_io import SerialIO  # noqa: E402


class _FakeSer:
    """只提供 handle_state 会用到的两个属性（不碰真实串口）。"""

    def __init__(self, is_open: bool = True) -> None:
        self.is_open = is_open


def _io(held: str = "", is_open: bool = True) -> SerialIO:
    """构造一个「打开着」的 io，但不真的打开串口。"""

    io = SerialIO(port="/run/hplc/serial/simcon", baudrate=9600)
    io._ser = _FakeSer(is_open)
    io._open = True
    io._device_realpath = held
    return io


def test_closed_when_not_opened() -> None:
    """没打开 → closed（不是 stale：stale 专指「以为在用，其实用不了」）。"""

    io = SerialIO(port="/run/hplc/serial/simcon", baudrate=9600)
    state = io.handle_state()
    assert state["state"] == "closed"


def test_stale_when_handle_points_to_old_device() -> None:
    """核心场景：打开时是 pts/38，软链现在指向别处 → stale，且说清该怎么修。"""

    io = _io(held="/dev/pts/38")
    current = io.link_target()
    if not current or current == "/dev/pts/38":
        pytest.skip("本机软链不存在或恰与假设一致，无法构造「指向旧设备」")
    state = io.handle_state()
    assert state["state"] == "stale"
    assert "旧设备" in state["detail"]
    assert "重建" in state["detail"]


def test_ok_when_handle_matches_current_link() -> None:
    """句柄与软链一致 → ok（正常通道不能被误判成假死）。"""

    io = _io(held="")
    io._device_realpath = io.link_target()
    state = io.handle_state()
    if not state["current"]:
        pytest.skip("本机软链不存在")
    assert state["state"] == "ok"


def test_stale_when_driver_reports_closed() -> None:
    """驱动说句柄已经关了，工作台还以为在用 → stale（不能当正常）。"""

    io = _io(held="", is_open=False)
    assert io.handle_state()["state"] == "stale"


def test_stale_when_link_broken() -> None:
    """软链被拆掉 → stale，detail 点名是哪个口。"""

    io = SerialIO(port="/run/hplc/serial/__not_exist_port__", baudrate=9600)
    io._ser = _FakeSer(True)
    io._open = True
    io._device_realpath = "/dev/pts/999"
    state = io.handle_state()
    assert state["state"] == "stale"
    assert "__not_exist_port__" in state["detail"] or "软链" in state["detail"]
