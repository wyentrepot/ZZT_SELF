"""外部日志格式识别与转换（需求 0047）。

现场/厂家工具导出的侦听台报文与工作台原生落盘格式不同，索引器直读会得到
0 帧，人工把行首改成方括号、把连续 hex 拆成空格才能入库。本模块把「识别 →
转换」做成一层：索引器读文件时按行识别格式，把外部格式转换成索引器已经认识
的原生行，字节内容与时间原样保留。

支持三种行头（按优先级依次尝试，首个匹配即用）：

1. **原生双括号**：``[000001][17:30:17.812]7E FF 02 …``（空格分隔帧体）
2. **原生单括号**：``[20261204-00:00:01:551]7E 81 09 0B …``
3. **厂家工具 ProtocolLisnter**（本次新增）::

       2026-12-04 00:00:01.5518|ProtocolLisnter.ListenMainForm|INFO|[GW_SMAnalysis:V 3.0.6]:7E81090B…

   行首 ``YYYY-MM-DD HH:MM:SS.ffff|模块|级别|[工具名:版本]:``，帧体为连续 hex
   （无空格），行尾 CRLF，文件可能带 UTF-8 BOM。

厂家帧体的两层差异（实测 74,826 行全量样本得出，见 REQS 0047）：

**① 时间头 + 字节分隔**：行首时间取前 3 位毫秒；连续 hex 按两字符一字节拆开。

**② 4-2 封装的头部/尾部长度不同**：原生帧体是
``7E FF 02 | GW头20 | FCH16 | 载荷区 | GW尾4 | 7E``；厂家帧体是
``7E 81 09 0B | 头10 | FCH16 | 载荷区 | 尾3 + FFFFFFFF | 7E``。
即厂家件在 FCH 前只有 14 字节头（原生 20+3=23 字节），尾部则是 3 字节 + 4 个
``FF`` 填充（原生 4 字节）。

按该口径重排成原生布局后，用同一套解析器还原：2,579 信标 / 133 SOF / 0 非法
定界符（直接喂厂家帧会解出大量「保留(4)/(5)/(6)/(7)」）。载荷区与 CRC 一律
原样搬移，不重算、不补删字节。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# 格式标识
FORMAT_NATIVE = "native"
FORMAT_VENDOR = "vendor"

# 厂家工具行头：YYYY-MM-DD HH:MM:SS.ffff|模块|级别|[工具名:版本]:payload
VENDOR_LINE_PATTERN = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})\s+"
    r"(?P<time>\d{2}:\d{2}:\d{2})\.(?P<fraction>\d{1,4})\s*\|"
    r"(?P<module>[^|]*)\|(?P<level>[^|]*)\|"
    r"\[(?P<tool>[^\]]*)\]:\s*(?P<payload>.*)$"
)

# 原生双括号 / 单括号头（与 log_service.HEADER_PATTERN 同口径，复制到这里
# 是为了让格式识别不依赖索引器内部实现，便于单独测试）
NATIVE_LINE_PATTERN = re.compile(
    r"^\[(?P<sequence>[^\]]+)\](?:\[(?P<time>[^\]]+)\])?(?P<payload>.*)$"
)

_HEX_ONLY = re.compile(r"(?i)^[0-9a-f]+$")

# 厂家 4-2 封装布局参数（单位：7E 之后、FCH 之前的字节数）
VENDOR_HEAD_SIZE = 14            # 厂家件头部
NATIVE_HEAD_SIZE = 20            # 原生件 GW 私有头（7E FF 02 之后）
HEAD_GAP = NATIVE_HEAD_SIZE - VENDOR_HEAD_SIZE   # 6 字节差距，由 GW_HEAD_FILL 补齐
NATIVE_TAIL_SIZE = 4             # 原生 GW 尾 4 字节
FCH_SIZE = 16


@dataclass(frozen=True)
class ImportedLine:
    """一行识别结果。``frame_hex`` 为空格分隔、可直接入库的帧体。"""

    sequence: str
    log_time: str            # HH:MM:SS.mmm
    frame_hex: str
    source_format: str       # native / vendor
    layouter: str            # "" 原样；"vendor42" 已做 4-2 布局重排


class FormatRecognitionError(ValueError):
    """行格式无法识别。消息里带行号与原因，调用方据此计数上报。"""

    def __init__(self, line_no: int, reason: str, sample: str = ""):
        self.line_no = line_no
        self.reason = reason
        self.sample = sample
        super().__init__(f"第 {line_no} 行：{reason}" + (f"（{sample}）" if sample else ""))


def _split_hex(payload: str) -> Optional[bytes]:
    """把一段纯 hex（可带空格）拆成字节；含非 hex 字符返回 None。"""
    compact = re.sub(r"\s+", "", payload or "")
    if not compact or not _HEX_ONLY.match(compact) or len(compact) % 2:
        return None
    try:
        return bytes.fromhex(compact)
    except ValueError:
        return None


def _space_hex(data: bytes) -> str:
    return " ".join(f"{byte:02X}" for byte in data)


def _vendor_to_native42(frame: bytes) -> Optional[bytes]:
    """厂家 4-2 封装 → 原生 4-2 封装；不需要或结构不符返回 None。

    厂家件的帧首决定了尾部长度，实测（全量 74,826 行，逐组验结构与 CRC）：
    ``81090B`` / ``81030B`` 的结尾是「3 字节 + 4 个 FF」共 7 字节；``01010B`` 的
    结尾只有 4 字节（3 字节 + 1 个 FF）。三类都在 FCH 前只有 14 字节头，比原生
    GW 头（20 字节）少 6 字节。

    因此按帧首查表决定尾部长度，再统一补齐 6 字节头部。转换只搬移字节：头部原样
    放回、尾部前 3 字节放到原生 GW 尾位置，载荷区与其中的 CRC 一个字节都不改。

    中间那 6 字节不能补 00：原生帧在 GW 头末尾同样位置是固定的
    ``1D 00 08|00 02 95 00`` 一带的机器描述字段，补 00 会让解析后端算出
    ``frame_len=0`` 并回「实际帧长度小于帧长度」。补成 :data:`GW_HEAD_FILL` 后，
    采样 80 帧有 92.5% 解出真实帧类型（中央信标/发现信标/SOF），补 00 是 0%。
    """
    if frame[-1] != 0x7E:
        return None
    tail_size = None
    for prefix, size in VENDOR_TAIL_BY_PREFIX:
        if frame.startswith(prefix):
            tail_size = size
            break
    if tail_size is None:
        return None
    body = frame[1:-1]
    if len(body) < VENDOR_HEAD_SIZE + FCH_SIZE + tail_size:
        return None
    head = body[:VENDOR_HEAD_SIZE]
    fch = body[VENDOR_HEAD_SIZE:VENDOR_HEAD_SIZE + FCH_SIZE]
    rest = body[VENDOR_HEAD_SIZE + FCH_SIZE:]
    region, tail = rest[: len(rest) - tail_size], rest[len(rest) - tail_size:]
    # 尾部前 3 字节放回原生 GW 尾 4 字节位置（左补 00），后面的 FF 填充丢弃
    native_tail = b"\x00" + tail[: NATIVE_TAIL_SIZE - 1]
    payload = b"\x7e\xff\x02" + head + GW_HEAD_FILL + fch + region + native_tail + b"\x7e"
    return payload


#: 厂家件缺失的 6 字节 GW 头，按原生真帧的固定形态补齐。
#: 补 00 会让解析后端判 frame_len=0 并回「实际帧长度小于帧长度」（实测 0% 解出）；
#: 补这个形态后同批样本 92.5% 解出真实帧类型，故按实测取它。
GW_HEAD_FILL = bytes.fromhex("1D0008029500")

#: 厂家帧首 → 尾部字节数（3 字节内容 + N 个 FF 填充）。命中即做 4-2 重排。
VENDOR_TAIL_BY_PREFIX = (
    (bytes.fromhex("7E81090B"), 7),   # 信标/SOF 主体，69,485 帧
    (bytes.fromhex("7E81030B"), 7),   # 截断引导帧，89 帧
    (bytes.fromhex("7E01010B"), 4),   # 网间协调帧，4,372 帧
)


def _normalize_fraction(fraction: str) -> str:
    """厂家毫秒位取前 3 位；不足 3 位右补 0。"""
    digits = (fraction or "0").ljust(3, "0")[:3]
    return digits


def looks_like_vendor_line(line: str) -> bool:
    return VENDOR_LINE_PATTERN.match(line) is not None


def recognize_line(line: str, line_no: int = 0) -> ImportedLine:
    """识别一行并归一到索引器口径。

    原生格式原样透出（只补空格分隔与时间归一）；厂家格式做时间换算与
    4-2 布局重排。无法识别时抛 :class:`FormatRecognitionError`。
    """
    text = line.rstrip("\r\n").lstrip("\ufeff")
    if not text.strip():
        raise FormatRecognitionError(line_no, "空行")

    native = NATIVE_LINE_PATTERN.match(text)
    if native:
        payload = native.group("payload")
        data = _split_hex(payload)
        if data is None:
            raise FormatRecognitionError(line_no, "头部可识别但帧体不是成对 hex", text[:80])
        log_time = _native_time(native.group("time"), native.group("sequence"))
        return ImportedLine(
            sequence=native.group("sequence"),
            log_time=log_time,
            frame_hex=_space_hex(data),
            source_format=FORMAT_NATIVE,
            layouter="",
        )

    vendor = VENDOR_LINE_PATTERN.match(text)
    if not vendor:
        raise FormatRecognitionError(line_no, "不是已知的三种行头之一", text[:80])

    data = _split_hex(vendor.group("payload"))
    if data is None:
        raise FormatRecognitionError(
            line_no, "厂家行头可识别，但冒号后的帧体不是纯 hex", text[:80]
        )
    log_time = f"{vendor.group('time')}.{_normalize_fraction(vendor.group('fraction'))}"
    layouter = ""
    if any(data.startswith(prefix) for prefix, _ in VENDOR_TAIL_BY_PREFIX):
        converted = _vendor_to_native42(data)
        if converted is None:
            raise FormatRecognitionError(
                line_no, "厂家帧体太短，不足一个 4-2 封装帧", data[:16].hex(" ").upper()
            )
        data = converted
        layouter = "vendor42"
    return ImportedLine(
        sequence=log_time.replace(":", "").replace(".", ""),
        log_time=log_time,
        frame_hex=_space_hex(data),
        source_format=FORMAT_VENDOR,
        layouter=layouter,
    )


_TAG_CLOCK = re.compile(
    r"(?:(?:\d{8}|\d{4}-\d{2}-\d{2})[T _-]*)?"
    r"(\d{2}):(\d{2}):(\d{2})(?:[.,:](\d{1,3}))?$"
)
_PLAIN_CLOCK = re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d{3})?$")


def _native_time(time_text: Optional[str], tag_text: Optional[str]) -> str:
    """原生行时间归一，规则与索引器一致（缺时间时留空，由索引器沿用上一行）。"""
    for candidate in (time_text, tag_text):
        if not candidate:
            continue
        if _PLAIN_CLOCK.match(candidate):
            return candidate
        match = _TAG_CLOCK.search(candidate.strip())
        if match:
            hour, minute, second, milli = match.groups()
            if int(hour) <= 23 and int(minute) <= 59 and int(second) <= 59:
                return f"{hour}:{minute}:{second}.{(milli or '000').ljust(3, '0')}"
    return ""


def detect_format(path, sample_lines: int = 50) -> dict:
    """只读探测文件格式，不建索引；供「识别失败给明确原因」用。

    返回 ``{"format": "native"|"vendor"|"mixed"|"unknown", "sampled": n,
    "vendor": n, "native": n, "unknown": n, "first_error": str|None}``。
    """
    from pathlib import Path

    source = Path(path).expanduser()
    counts = {"vendor": 0, "native": 0, "unknown": 0}
    sampled = 0
    first_error = None
    with source.open("rb") as stream:
        for index, raw in enumerate(stream, start=1):
            if sampled >= sample_lines:
                break
            line = raw.decode("utf-8-sig", errors="ignore").rstrip("\r\n")
            if not line.strip():
                continue
            sampled += 1
            try:
                result = recognize_line(line, index)
            except FormatRecognitionError as exc:
                counts["unknown"] += 1
                if first_error is None:
                    first_error = str(exc)
                continue
            counts[result.source_format] += 1
    if counts["vendor"] and counts["native"]:
        kind = "mixed"
    elif counts["vendor"]:
        kind = "vendor"
    elif counts["native"]:
        kind = "native"
    else:
        kind = "unknown"
    return {"format": kind, "sampled": sampled, **counts, "first_error": first_error}
