"""单抄（AFN 02H-F1）数据单元构帧口径回归（REQS-0053 抄读不通根因）。

问题（2026-12-08 实测）：``POST /api/simcon/batch_read`` 的 ``mode=single`` 走
AFN 02H-F1，但数据单元按 F1H-F1（并发抄表）的四字节头构：
``规约类型 + 保留(00) + 长度L(2B LE)``。CCO 侧 02H-F1 的解析口径是
``规约类型(1B) + 报文长度(1B) + 报文``（gw13762.c：
``p_rx->bufflen < 2 + p_rx->buff[1]``、``dlt645GetAddr(&buff[2], buff[1])``；
parser_lib 解析侧同一口径：``proto, plen = data[0], data[1]``）。

后果：CCO 读到的“长度”是被当作保留位的 0x00 → 645 地址提不出来 →
``no addr, bcast mode to meter`` → 按广播下发，拿不到表的 645 应答。

本组测试钉死两种模式各自的头格式：
- ``mode=single`` → 02H-F1：``proto(1B) + len(1B) + payload``
- ``mode=batch``  → F1H-F1：``proto(1B) + 00 + len(2B LE) + payload``（不变）

全部离线：桩 io 只记录下发帧，不触串口。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sim_concentrator.batch import BatchReadJob
from sim_concentrator.frame_codec import decode_frame, fn_to_dt

METER = "123456789012"
ITEM = "02010100"


class _CaptureIO:
    """只记录下发帧的桩：rx 历史恒空，_read_one 等满 timeout 后落 timeout 行。"""

    def __init__(self) -> None:
        self.sent = []

    def send_frame(self, raw: bytes) -> None:
        self.sent.append(bytes(raw))

    def rx_history(self):
        return []


def _appdata_start(raw: bytes) -> int:
    """下行本地帧（R=6B，无地址域）里数据单元起点：68+L2+C1+R6+AFN1+DT1+DT2。"""
    return 1 + 2 + 1 + 6 + 1 + 2


def _send_one(mode: str) -> bytes:
    io = _CaptureIO()
    job = BatchReadJob(io, [METER], mode=mode, timeout=0.05)
    job._read_one(METER)
    assert io.sent, "没有下发帧"
    return io.sent[0]


def test_single_mode_data_unit_is_proto_plus_one_byte_length():
    """mode=single：02H-F1 必须是 规约类型 + 1 字节长度 + 报文（CCO 才提得到地址）。"""
    raw = _send_one("single")
    decoded = decode_frame(raw)
    assert decoded["fields"]["AFN"]["raw"] == 0x02
    assert decoded["fields"]["FN"]["raw"] == 1

    start = _appdata_start(raw)
    proto, plen = raw[start], raw[start + 1]
    payload = raw[start + 2:start + 2 + plen]

    assert proto == 0x02, "645-2007 规约类型"
    assert payload[:1] == b"\x68", "长度后紧跟内嵌 645 帧头 68H"
    assert payload[-1:] == b"\x16", "内嵌 645 帧以 16H 结束"
    # 长度域必须与真实报文逐字节一致（多一字节 CCO 就提不到地址）
    assert start + 2 + plen == len(raw) - 2, "长度域应恰好覆盖到 CS 之前"


def test_single_mode_carries_meter_address_plain_order():
    """单抄帧内嵌 645 地址域 = 表地址人读顺序（本台实测：反序会被判不在档案）。"""
    raw = _send_one("single")
    start = _appdata_start(raw)
    plen = raw[start + 1]
    payload = raw[start + 2:start + 2 + plen]
    assert payload[1:7] == bytes.fromhex("123456789012"), "123456789012 直接作地址域"


def test_batch_mode_keeps_concurrent_header():
    """mode=batch（F1H-F1）保持 规约 + 保留 00 + L2 小端 + 报文，不被一并改掉。"""
    raw = _send_one("batch")
    decoded = decode_frame(raw)
    assert decoded["fields"]["AFN"]["raw"] == 0xF1
    start = _appdata_start(raw)
    proto, reserved = raw[start], raw[start + 1]
    plen = raw[start + 2] | (raw[start + 3] << 8)
    payload = raw[start + 4:start + 4 + plen]
    assert (proto, reserved) == (0x02, 0x00)
    assert payload[:1] == b"\x68" and payload[-1:] == b"\x16"
    assert start + 4 + plen == len(raw) - 2
