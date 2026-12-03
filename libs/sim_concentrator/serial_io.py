"""可读写串口通道：模拟集中器与 CCO 模块通信的串口 IO。

区别于 listener 的只读监听（SerialCaptureService），本通道：
- 独占打开一个 COM；
- 读线程持续读字节，按 1376.2 帧结构切帧入队（复用 frame_codec.extract_frame）；
- 写队列 + 写锁，支持并发下发（send_frame / send_hex）。

用法：
    io = SerialIO(port="COM3", baudrate=115200)
    io.open()
    io.send_frame(raw_bytes)
    frame = io.recv_frame(timeout=5.0)   # 阻塞取一帧
    io.close()
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from shared.serial_mapping import SerialPortCatalog, SerialPortMapping
from shared.serial_resources import SerialResourceConflict, SerialResourceRegistry

from sim_concentrator.frame_codec import (
    scan_frame,
    frame_to_hex,
    hex_to_bytes,
)


def scan_any_frame(buf: bytes):
    """切一帧（单 68 统一：CCO 本地 = 单 68 标准帧）。"""
    return scan_frame(buf)


try:
    import serial
    from serial.tools import list_ports
    _SERIAL_AVAILABLE = True
except ImportError:  # pragma: no cover - 无 pyserial 环境
    serial = None
    list_ports = None
    _SERIAL_AVAILABLE = False


def available() -> bool:
    return _SERIAL_AVAILABLE


def _mapping_by_id(catalog: SerialPortCatalog, mapping_id: str) -> SerialPortMapping | None:
    wanted = str(mapping_id or "").strip()
    for mapping in catalog.mappings:
        if mapping.id == wanted:
            return mapping
    return None


# ---------------------------------------------------------------------------
# WSL usbipd BusId 解析（稳定串口锚点）
# ---------------------------------------------------------------------------
_VHCI_STATUS_PATH = "/sys/devices/platform/vhci_hcd.0/status"


def vhci_busid_map() -> dict[str, str]:
    """解析 vhci_hcd status，返回 {local_busid: usbipd_busid}。

    WSL 内 usbip 挂载的 USB 设备在 status 里形如：
        hub port sta spd dev      sockfd local_busid
        hs  0001 006 002 00060001 000003 1-2
    dev 字段（00060001）= bus(0006) + port(0001)，编码了 Windows 侧
    usbipd 的 BusId（6-1）。local_busid（1-2）是 vhci 分配的漂移节点，
    与 tty 的 LOCATION 一致。本函数把两者关联起来，供按 BusId 稳定识别。
    """
    mapping: dict[str, str] = {}
    try:
        text = Path(_VHCI_STATUS_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return mapping
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        hub, port, sta, spd, dev, sockfd, local_busid = parts[:7]
        if hub in ("hub",):
            continue
        try:
            dev_int = int(dev, 16)
        except ValueError:
            continue
        if dev_int == 0:
            continue
        bus = dev_int >> 16
        port_no = dev_int & 0xFFFF
        usbipd_busid = f"{bus}-{port_no}"
        mapping[local_busid] = usbipd_busid
    return mapping


def device_busid(device: str, port_info: Any = None) -> str:
    """返回某 tty 设备对应的 usbipd BusId（如 6-1）；无法解析返回空串。

    device: /dev/ttyUSB1 等；port_info: pyserial 的 ListPortInfo（可选，提供 location）。
    """
    # 1) 优先用 pyserial 的 location（= vhci local_busid，如 1-2）
    location = ""
    if port_info is not None:
        location = str(getattr(port_info, "location", "") or "").strip()
    if not location and _SERIAL_AVAILABLE:
        try:
            for info in list_ports.comports():
                if str(getattr(info, "device", "") or "") == device:
                    location = str(getattr(info, "location", "") or "").strip()
                    break
        except Exception:
            pass
    if location:
        # location 可能带接口后缀（如 1-1:1.0 对应 CH342 双串口），
        # vhci status 的 local_busid 是纯端口（1-1）——取冒号前的部分匹配。
        vhci = vhci_busid_map()
        base_location = location.split(":")[0] if ":" in location else location
        busid = vhci.get(base_location)
        if not busid:
            return ""
        # 双口设备（CH342）返回 busid:interface（如 5-2:1.0），单口返回纯 busid（6-1）
        if ":" in location:
            interface = location.split(":", 1)[1]
            return f"{busid}:{interface}"
        return busid
    return ""


def _natural_device_key(device: str) -> tuple:
    """COM10 排在 COM2 之后：按数字段数值排序。"""
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in re.split(r"(\d+)", device)
    )


def _find_device_by_busid(catalog: SerialPortCatalog, busid: str) -> str | None:
    """枚举当前真实端口，返回第一个 usbipd BusId 与给定值匹配的设备名。

    WSL 稳定锚点：即使 tty 节点漂移，只要 USB 物理口不变，busid 就稳定。
    """
    if not _SERIAL_AVAILABLE:
        return None
    wanted = str(busid or "").strip().lower()
    if not wanted:
        return None
    for info in list_ports.comports():
        device = str(getattr(info, "device", "") or "").strip()
        if not device:
            continue
        if device_busid(device, info).lower() == wanted:
            return device
    return None


def _auto_select_port(catalog: SerialPortCatalog) -> str | None:
    """无显式端口时自动选择一个可用串口（默认值，可随时用 port 覆盖）。

    规则：排除已被启用映射认领的端口（侦听台/模块日志等专用口），
    蓝牙虚拟串口排到最后，余下按 COM 号自然序取第一个；无可用串口返回 None。
    """
    if not _SERIAL_AVAILABLE:
        return None
    claimed: set[str] = set()
    for mapping in catalog.mappings:
        if mapping.enabled:
            claimed |= mapping.aliases()
    candidates: list[tuple[int, tuple, str]] = []
    for info in list_ports.comports():
        device = str(getattr(info, "device", "") or "").strip()
        if not device or device.lower() in claimed:
            continue
        description = str(getattr(info, "description", "") or "")
        is_bluetooth = "bluetooth" in description.lower() or "蓝牙" in description
        candidates.append((1 if is_bluetooth else 0, _natural_device_key(device), device))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def list_serial_port_details(catalog: SerialPortCatalog | None = None) -> list[dict[str, Any]]:
    """枚举实际端口并合并可维护的映射端口（含离线配置项）。

    WSL 下优先按 usbipd BusId（vhci status 解析）匹配映射，实现稳定识别。
    """
    catalog = catalog or SerialPortCatalog.load()
    raw_ports = list_ports.comports() if _SERIAL_AVAILABLE else []
    # 为每个真实端口解析 usbipd BusId（WSL 稳定锚点）
    device_busids: dict[str, str] = {}
    for info in raw_ports:
        device = str(getattr(info, "device", "") or "").strip()
        if not device:
            continue
        busid = device_busid(device, info)
        if busid:
            device_busids[device] = busid
    return catalog.merge_system_ports(raw_ports, device_busids=device_busids)


def list_serial_ports(catalog: SerialPortCatalog | None = None) -> list[str]:
    """兼容旧调用：仅返回端口设备名，映射详情请使用 list_serial_port_details。"""
    return [str(item["device"]) for item in list_serial_port_details(catalog)]


def resolve_serial_config(
    port: str | None = None,
    *,
    mapping_id: str | None = None,
    baudrate: int | None = None,
    bytesize: int | None = None,
    parity: str | None = None,
    stopbits: int | None = None,
    catalog: SerialPortCatalog | None = None,
) -> dict[str, Any]:
    """将 mapping_id、COM 或 Linux 设备名收敛为当前平台可打开的串口参数。

    优先级：显式 mapping_id > 显式 port > 自动选择。模拟集中器不绑定固定
    映射：未提供端口时自动选择一个可用串口（排除侦听台/模块日志等已映射
    端口，蓝牙虚拟串口靠后），缺省串口参数 9600/E/8/1（1376.2 本地总线）。
    显式指定未映射端口时保持 115200/N/8/1 兼容默认值。
    """
    catalog = catalog or SerialPortCatalog.load()
    mapping: SerialPortMapping | None = None
    if mapping_id:
        mapping = _mapping_by_id(catalog, mapping_id)
        if mapping is None:
            raise ValueError(f"未找到串口映射：{mapping_id}")
        if not mapping.enabled:
            raise ValueError(f"串口映射已禁用：{mapping_id}")
    elif port:
        mapping = catalog.find(port)
    else:
        # 无显式端口：自动选择可用串口（默认值，不锁定到具体 COM 号）。
        auto_port = _auto_select_port(catalog)
        if not auto_port:
            raise ValueError(
                "未找到可用串口：请接入串口设备，或在任务/请求中显式指定 port")
        return {
            "port": auto_port,
            "mapping_id": "",
            "port_identity": {
                "mapping_id": "",
                "device": auto_port,
                "label": "",
                "usage": "",
                "module": "",
            },
            # 1376.2 本地总线缺省参数（沿用原 simcon 映射约定）
            "baudrate": 9600 if baudrate is None else int(baudrate),
            "bytesize": 8 if bytesize is None else int(bytesize),
            "parity": "E" if parity is None else str(parity).upper(),
            "stopbits": 1 if stopbits is None else int(stopbits),
        }

    if mapping is not None:
        # WSL 下优先按 usb_busid 定位真实设备（稳定锚点），回退静态 linux_device
        resolved_port = mapping.device_for()
        if mapping.usb_busid and os.name != "nt":
            live = _find_device_by_busid(catalog, mapping.usb_busid)
            if live:
                resolved_port = live
        identity = mapping.as_dict()
        identity["device"] = resolved_port
        return {
            "port": resolved_port,
            "mapping_id": mapping.id,
            "port_identity": identity,
            "baudrate": mapping.baudrate if baudrate is None else int(baudrate),
            "bytesize": mapping.bytesize if bytesize is None else int(bytesize),
            "parity": mapping.parity if parity is None else str(parity).upper(),
            "stopbits": mapping.stopbits if stopbits is None else int(stopbits),
        }

    resolved_port = str(port).strip()
    if not resolved_port:
        raise ValueError("必须提供串口或 mapping_id")
    return {
        "port": resolved_port,
        "mapping_id": "",
        "port_identity": {
            "mapping_id": "",
            "device": resolved_port,
            "label": "",
            "usage": "",
            "module": "",
        },
        "baudrate": 115200 if baudrate is None else int(baudrate),
        "bytesize": 8 if bytesize is None else int(bytesize),
        "parity": "N" if parity is None else str(parity).upper(),
        "stopbits": 1 if stopbits is None else int(stopbits),
    }


class SerialIO:
    """独占串口通道：读线程切帧入队 + 写锁发送。"""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 0.2,
                 bytesize: int = 8, parity: str = "N", stopbits: int = 1,
                 write_timeout: float = 5.0,
                 port_identity: dict[str, Any] | None = None,
                 resource_registry: SerialResourceRegistry | None = None,
                 journal=None,
                 auto_responder=None):
        """auto_responder：可选常驻应答器（Responder 实例）。

        协议约定：集中器任何时刻收到模块主动上报帧都应回确认（如 06H-F230 →
        00H-F1），与测试步骤/期待无关。该应答挂在读线程，收到完整帧即判定，
        不依赖 step/verify 执行窗口。

        write_timeout：单次 write 的驱动级超时。部分虚拟/USB 串口驱动在
        对端未接收时会让 write 永久阻塞（实测 COM4 首帧即挂死），不设
        超时会让 verify/step 线程无界挂起。
        """
        if not _SERIAL_AVAILABLE:
            raise RuntimeError("缺少 pyserial 依赖，请先安装：pip install pyserial")
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.write_timeout = write_timeout
        self.port_identity = dict(port_identity or {
            "mapping_id": "", "device": port, "label": "", "usage": "", "module": "",
        })
        # 会话帧日志（FrameJournal，可选）：tx 在 send_frame 记录，rx 在读线程记录
        self.journal = journal
        self._resource_registry = resource_registry or SerialResourceRegistry()
        self._resource_owner_id = "simcon:" + str(id(self))
        self._ser = None
        self._read_stop = threading.Event()
        self._read_thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()
        # 接收队列有界（REQS-0039 LR-5）：batch 抄表期间无人消费 recv 队列，
        # 无界队列会让 pending_frames 单调增长；满时丢最旧帧并计数背压。
        self._rx_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=2048)
        # 历史帧记录：读线程收到的所有完整帧（供 expect_history / 主动上报验证）。
        # 条目为 (seq, frame)，seq 为单调递增帧序号（REQS-0039 LR-4）：匹配游标
        # 按 seq 记，与“只保留最近 1000 条”的截断解耦。旧 len() 游标在历史到顶
        # 后恒等，hist[seen:] 永远为空 → 高频长跑全部应答超时（req0007 实测）。
        self._rx_entries: list = []
        self._rx_seq = 0
        self._rx_dropped = 0
        self._open = False
        #: 打开时解析到的真实设备节点（``handle_state`` 用它比对软链是否被重建过）
        self._device_realpath = ""
        self._auto_responder = auto_responder

    # -- 生命周期 -------------------------------------------------------
    # 字符参数 → pyserial 常量映射
    _PARITY_MAP = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                   "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
                   "S": serial.PARITY_SPACE}
    _BYTESIZE_MAP = {5: serial.FIVEBITS, 6: serial.SIXBITS,
                     7: serial.SEVENBITS, 8: serial.EIGHTBITS}
    _STOPBITS_MAP = {1: serial.STOPBITS_ONE, 2: serial.STOPBITS_TWO}

    def _resource_aliases(self) -> tuple[str, ...]:
        return tuple(
            value for value in (
                self.port,
                self.port_identity.get("device"),
                self.port_identity.get("windows_com"),
                self.port_identity.get("linux_device"),
            ) if value
        )

    def _reserve_serial_resource(self) -> None:
        try:
            self._resource_registry.reserve(
                self._resource_owner_id,
                label="模拟集中器",
                resource_id=str(self.port_identity.get("mapping_id") or ""),
                aliases=self._resource_aliases(),
            )
        except SerialResourceConflict as exc:
            raise RuntimeError(
                f"串口 {self.port} 已被后端会话“{exc.owner_label}”占用（{exc.owner_id}）"
            ) from exc

    def _release_serial_resource(self) -> None:
        self._resource_registry.release(self._resource_owner_id)

    def open(self) -> bool:
        if self._open:
            return True
        reserved = False
        try:
            self._reserve_serial_resource()
            reserved = True
            self._ser = serial.Serial(
                port=self.port, baudrate=self.baudrate,
                bytesize=self._BYTESIZE_MAP.get(self.bytesize, serial.EIGHTBITS),
                parity=self._PARITY_MAP.get(self.parity.upper(), serial.PARITY_NONE),
                stopbits=self._STOPBITS_MAP.get(self.stopbits, serial.STOPBITS_ONE),
                timeout=self.timeout,
                write_timeout=self.write_timeout,
            )
            # 记住**打开那一刻**这个口真正指向哪个设备节点：软链后来重建过就能比对出来
            # （通道假死自检的依据，见 handle_state）。
            try:
                self._device_realpath = os.path.realpath(self.port) if self.port else ""
            except OSError:
                self._device_realpath = ""
            self._open = True
            self._read_stop.clear()
            self._read_thread = threading.Thread(
                target=self._run, name=f"simcon-rx-{self.port}", daemon=True)
            self._read_thread.start()
            return True
        except Exception:
            if reserved:
                self._release_serial_resource()
            self._ser = None
            self._open = False
            raise

    def close(self) -> None:
        self._read_stop.set()
        t, self._read_thread = self._read_thread, None
        if t is not None:
            t.join(timeout=2.0)
        if self._ser is not None:
            try:
                if self._ser.is_open:
                    self._ser.close()
            except Exception:
                pass
            self._ser = None
        self._open = False
        self._release_serial_resource()

    def is_open(self) -> bool:
        return self._open

    # -- 句柄有效性（通道假死自检，2026-12-03） ---------------------------
    #
    # 实测症状（2026-12-03）：串口桥把端口重建过（软链换到新 pts），工作台进程
    # 仍握着**重建前**的旧句柄。桥侧 `state=streaming`、`client_connected=true`，
    # 一切看着正常；工作台一写就 `[Errno 5] Input/output error`，而**同一时刻**
    # 手工往软链写一帧，CCO 立刻应答。用例把这个报成 blocked，看起来像「用例坏了」。
    #
    # 所以「是否打开」不能只信 self._open 这个布尔值，还要问一句：
    # **我手里这个句柄，是不是还指向软链现在指向的那个设备？**

    def handle_target(self) -> str:
        """本对象打开时用的**设备节点真实路径**（解析软链后的）；取不到 → ``""``。"""

        target = getattr(self, "_device_realpath", "")
        if target:
            return target
        try:
            return os.path.realpath(self.port) if self.port else ""
        except OSError:
            return ""

    def link_target(self) -> str:
        """``self.port`` 这条软链**现在**指向什么；符号链接断了 → ``""``。"""

        try:
            return os.path.realpath(self.port) if self.port else ""
        except OSError:
            return ""

    def handle_state(self) -> Dict[str, Any]:
        """句柄健康体检：``{"state": ok|stale|closed|error, "detail": 人话, ...}``。

        ``stale`` 就是「桥说连着、其实这个句柄已经指向别的设备（或已断）」——
        这是必须主动重建的那种假活，绝不能让上层把它当成正常通道。
        """

        state = "closed"
        detail = "串口未打开"
        current = self.link_target()
        held = self.handle_target()
        if self._open:
            try:
                still_open = bool(self._ser is not None and self._ser.is_open)
            except Exception:  # noqa: BLE001 - 驱动异常不能让体检本身崩
                still_open = False
            if not still_open:
                state, detail = "stale", "句柄已失效（驱动报未打开），但工作台仍认为在用"
            elif held and current and held != current:
                state = "stale"
                detail = ("句柄指向旧设备（打开时 %s，现在软链指向 %s）："
                          "端口被重建过，需要重建通道" % (held, current))
            elif not current:
                state, detail = "stale", "软链 %s 已断（端口被拆除或重建中）" % self.port
            else:
                state = "ok"
                detail = "句柄指向当前设备 %s" % current
        return {"state": state, "detail": detail, "held": held, "current": current,
                "port": self.port}

    # -- 读线程 ----------------------------------------------------------
    def _run(self) -> None:
        """读线程：累积字节，按 1376.2 帧切帧入队。"""
        buf = b""
        while not self._read_stop.is_set():
            try:
                data = self._ser.read(512)
            except Exception:
                break
            if not data:
                continue
            buf += data
            # 连续切出完整帧（跳过前导脏字节）
            while True:
                frame, consumed = scan_any_frame(buf)
                if frame is not None:
                    self._record_rx(frame)
                    if self.journal is not None:
                        try:
                            self.journal.append("rx", frame)
                        except Exception:
                            pass
                if frame is None:
                    break
                # 常驻自动应答：任何时刻收到完整帧，若命中规则（如 06H-F230 →
                # 00H-F1 确认）立即回包，与测试步骤/期待无关（协议默认行为）。
                if self._auto_responder is not None:
                    try:
                        reply = self._auto_responder.reply_for(frame)
                        if reply:
                            self.send_frame(reply)
                    except Exception:
                        # 自动应答失败不影响读线程主链路
                        pass
                self._enqueue_rx(frame)
                buf = buf[consumed:]
        # 退出前排空剩余（可选）
        if buf:
            # 保留以便将来 flush 语义；此处直接丢弃即可
            pass

    # -- 发送 ------------------------------------------------------------
    def send_frame(self, raw: bytes) -> int:
        """发送一帧字节，返回发送字节数。"""
        with self._write_lock:
            if not self._open or self._ser is None:
                raise RuntimeError("串口未打开")
            n = self._ser.write(raw)
        if self.journal is not None:
            try:
                self.journal.append("tx", raw)
            except Exception:
                pass
        return n

    def send_hex(self, hex_str: str) -> int:
        return self.send_frame(hex_to_bytes(hex_str))

    # -- 接收 ------------------------------------------------------------
    def recv_frame(self, timeout: Optional[float] = None) -> Optional[bytes]:
        """阻塞取一帧；超时返回 None。timeout=None 表示永不超时。"""
        try:
            return self._rx_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def _record_rx(self, frame: bytes) -> None:
        """历史登记：单调 seq 递增入表，超过 1000 条从头截断（REQS-0039 LR-4）。"""
        self._rx_seq += 1
        self._rx_entries.append((self._rx_seq, frame))
        if len(self._rx_entries) > 1000:
            del self._rx_entries[: len(self._rx_entries) - 1000]

    def pending_frames(self) -> int:
        return self._rx_queue.qsize()

    def _enqueue_rx(self, frame: bytes) -> None:
        """入队；队列满时丢最旧一帧再放（有界背压，防 48h 内存单调增长）。"""
        try:
            self._rx_queue.put_nowait(frame)
        except queue.Full:
            try:
                self._rx_queue.get_nowait()
                self._rx_dropped += 1
            except queue.Empty:
                pass
            try:
                self._rx_queue.put_nowait(frame)
            except queue.Full:
                self._rx_dropped += 1

    def dropped_frames(self) -> int:
        """接收队列满后被丢弃的帧累计数（背压指标，REQS-0039 LR-5）。"""
        return self._rx_dropped

    def drain_rx(self) -> int:
        """排空接收队列（背压复位），返回取出的帧数。"""
        n = 0
        while True:
            try:
                self._rx_queue.get_nowait()
                n += 1
            except queue.Empty:
                return n

    def rx_history(self) -> list:
        """返回收到的所有完整帧（bytes 列表，供主动上报验证/历史查询）。"""
        return [frame for _, frame in self._rx_entries]

    def rx_cursor(self) -> int:
        """当前历史末帧的单调序号（匹配游标基线；0 表示尚无帧）。"""
        return self._rx_seq

    def rx_history_since(self, last_seq: int) -> tuple[list, int]:
        """返回 (last_seq 之后的新帧列表, 新游标)。

        游标为单调帧序号（REQS-0039 LR-4）：即使基线帧已被 1000 条截断挤掉，
        也只是从现存最早帧起返回——不会把历史尾巴当新帧，更不会恒为空。
        entry seq 连续递增，first_seq + 下标即帧序号。
        """
        entries = list(self._rx_entries)
        if not entries:
            return [], max(int(last_seq), 0)
        start = int(last_seq) - entries[0][0] + 1
        if start < 0:
            start = 0
        frames = [frame for _, frame in entries[start:]]
        return frames, max(int(last_seq), entries[-1][0])
