#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""serial_agent_win.py — 8766 进程内的 Windows 串口代理（契约见 contract/contract.json）。

职责只有四件事：

  1. 枚举系统里的 COM（pyserial list_ports），叠加自己的持有表与禁用表；
  2. 按 WSL 的要求打开一个 COM，把字节泵到 WSL 指定的 127.0.0.1:<data_port>；
  3. 关 handle、改速率（只重开该 COM）；
  4. 维护禁用表 blocked.json（人工否决，落盘，WSL 调不动）。

不做 HTTP：宿主把 (method, path, payload, client_addr) 交给 ``dispatch()``，拿回
(status, payload)，由宿主套现有 JSON 包络。这样这个模块能脱离 HTTP 单测。

部署：本文件随 8766 宿主一起复制到 D:\\13-fc_tool\\01-win服务器-通道管理\\，
宿主用 ``from serial_agent_win import SerialAgent, AgentError, dispatch`` 引入。
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import uuid

CONTRACT_VERSION = 1
COM_RE = re.compile(r"^COM\d{1,3}$")
PARITIES = {"N": "N", "E": "E", "O": "O", "M": "M", "S": "S"}
HTTP_CODES = {
    "COM_BLOCKED": 409,
    "COM_ABSENT": 404,
    "COM_BUSY": 409,
    "BAD_PARAMS": 400,
    "HANDLE_INVALID": 404,
    "FORBIDDEN": 403,
    "CONTRACT_VERSION_MISMATCH": 409,
}


class AgentError(Exception):
    def __init__(self, code: str, message: str = "", detail=None):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message
        self.detail = detail
        self.http = HTTP_CODES.get(code, 500)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def atomic_write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


_LOG_PATH = ""
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_HANDLE = None


def agent_log(msg: str) -> None:
    """8766 进程内中继的专用日志：泵线程事件与计数都落文件，不再只有 last_error。"""
    global _LOG_HANDLE
    try:
        if not _LOG_PATH:
            return
        if _LOG_HANDLE is None:
            os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
            globals()["_LOG_HANDLE"] = open(_LOG_PATH, "a", encoding="utf-8")
        elif os.path.exists(_LOG_PATH) and os.path.getsize(_LOG_PATH) >= _LOG_MAX_BYTES:
            _LOG_HANDLE.close()
            old = _LOG_PATH + ".1"
            if os.path.exists(old):
                os.remove(old)
            os.replace(_LOG_PATH, old)
            globals()["_LOG_HANDLE"] = open(_LOG_PATH, "a", encoding="utf-8")
        _LOG_HANDLE.write("[%s] %s\n" % (now_iso(), msg))
        _LOG_HANDLE.flush()
    except Exception:
        pass


def _default_opener(com: str, params: dict):
    """默认用 pyserial 打开；测试里注入替身。"""
    import serial  # noqa: PLC0415 只在真正开串口时依赖

    return serial.Serial(
        port=com,
        baudrate=params["baudrate"],
        bytesize=params["bytesize"],
        parity=params["parity"],
        stopbits=params["stopbits"],
        timeout=0.2,
        write_timeout=1.0,
    )


def _default_lister() -> list:
    """返回 [{'com','device'}]；拿不到返回空表（非 Windows 环境）。"""
    try:
        from serial.tools import list_ports  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return []
    items = []
    for port in list_ports.comports():
        desc = re.sub(r"\s*\(COM\d+\)\s*$", "", (port.description or "").strip())
        items.append({"com": port.device.upper(),
                      "device": "%s (%s)" % (desc, port.device) if desc and desc != "n/a"
                      else port.device})
    return items


def _norm_com(value) -> str:
    com = str(value or "").strip().upper()
    if not COM_RE.match(com):
        raise AgentError("BAD_PARAMS", "COM 名非法：%r" % value)
    return com


def _norm_params(body: dict) -> dict:
    try:
        baud = int(body.get("baudrate") or 115200)
    except (TypeError, ValueError):
        raise AgentError("BAD_PARAMS", "baudrate 不是整数") from None
    if not 50 <= baud <= 4_000_000:
        raise AgentError("BAD_PARAMS", "baudrate 超范围：%s" % baud)
    try:
        bytesize = int(body.get("bytesize") or 8)
    except (TypeError, ValueError):
        raise AgentError("BAD_PARAMS", "bytesize 不是整数") from None
    if bytesize not in (5, 6, 7, 8):
        raise AgentError("BAD_PARAMS", "bytesize 只支持 5-8")
    parity = str(body.get("parity") or "N").strip().upper()
    if parity not in PARITIES:
        raise AgentError("BAD_PARAMS", "parity 只支持 N/E/O/M/S")
    try:
        stop = float(body.get("stopbits") or 1)
    except (TypeError, ValueError):
        raise AgentError("BAD_PARAMS", "stopbits 不是数字") from None
    if stop not in (1.0, 1.5, 2.0):
        raise AgentError("BAD_PARAMS", "stopbits 只支持 1/1.5/2")
    return {"baudrate": baud, "bytesize": bytesize, "parity": PARITIES[parity],
            "stopbits": stop}


class Handle:
    """一个 COM 的持有记录 + 两条泵线程。"""

    def __init__(self, handle_id: str, com: str, port_id: str, params: dict, serial_obj, sock):
        self.id = handle_id
        self.com = com
        self.port_id = port_id
        self.params = dict(params)
        self.serial = serial_obj
        self.sock = sock
        self.opened_at = now_iso()
        self.rx_bytes = 0
        self.tx_bytes = 0
        self.dropped_bytes = 0
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.last_error = ""
        self.last_stat_log = 0.0
        self.reopen_count = 0
        self._opener = None
        self.io_lock = threading.Lock()  # 泵 I/O 与关开串口（baud/自检）互斥

    def set_opener(self, opener) -> None:
        self._opener = opener

    def start_pumps(self) -> None:
        self.threads = [
            threading.Thread(target=self._read_com, name="com->tcp-%s" % self.com, daemon=True),
            threading.Thread(target=self._write_com, name="tcp->com-%s" % self.com, daemon=True),
        ]
        for th in self.threads:
            th.start()

    def _read_com(self) -> None:
        while not self.stop.is_set():
            try:
                with self.io_lock:
                    data = self.serial.read(4096)
            except Exception as exc:  # noqa: BLE001 串口拔了会抛各种
                self.last_error = "读串口失败：%s" % exc
                if self._reopen_serial():
                    continue
                break
            if data:
                self.rx_bytes += len(data)
                self._log_stat()
            try:
                self.sock.sendall(data)
            except OSError as exc:
                self.last_error = "写 TCP 失败：%s" % exc
                break
        self.stop.set()

    def _write_com(self) -> None:
        self.sock.settimeout(0.5)
        while not self.stop.is_set():
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                self.last_error = "读 TCP 失败：%s" % exc
                break
            if not data:
                break
            self.tx_bytes += len(data)
            self._log_stat()
            try:
                with self.io_lock:
                    self.serial.write(data)
                    self.serial.flush()
            except Exception as exc:  # noqa: BLE001
                self.last_error = "写串口失败：%s" % exc
                agent_log("%s %s 写串口失败（tx=%d 已收 %dB）：%s；就地重开 COM 自检" %
                          (self.id, self.com, self.tx_bytes, self.rx_bytes, exc))
                if self._reopen_serial():
                    continue
                break
        self.stop.set()

    def _log_stat(self) -> None:
        now = time.time()
        if now - self.last_stat_log >= 5.0:
            self.last_stat_log = now
            agent_log("%s %s stat rx=%d tx=%d reopen=%d" %
                      (self.id, self.com, self.rx_bytes, self.tx_bytes, self.reopen_count))

    def _reopen_serial(self) -> None:
        """写失败后的自检：同参数关开 COM（主机侧管线重置），不重枚举 USB 设备。"""
        with self.io_lock:
            try:
                self.serial.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.serial = (self._opener or _default_opener)(self.com, self.params)
                self.reopen_count += 1
                agent_log("%s %s COM 自检重开完成（第 %d 次）" %
                          (self.id, self.com, self.reopen_count))
                return True
            except Exception as exc:  # noqa: BLE001 重开失败交由外层拆链重开
                agent_log("%s %s COM 自检重开失败：%s" % (self.id, self.com, exc))
                self.last_error = "COM 自检重开失败：%s" % exc
                return False

    def close(self) -> None:
        self.stop.set()
        for th in self.threads:
            if th is not threading.current_thread():
                th.join(timeout=1.5)
        self.threads = []
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            self.serial.close()
        except Exception:  # noqa: BLE001
            pass

    def view(self) -> dict:
        return {"handle": self.id, "com": self.com, "port_id": self.port_id,
                "baudrate": self.params["baudrate"], "opened_at": self.opened_at,
                "rx_bytes": self.rx_bytes, "tx_bytes": self.tx_bytes,
                "dropped_bytes": self.dropped_bytes, "last_error": self.last_error}


class SerialAgent:
    def __init__(self, run_dir: str, opener=None, lister=None, connector=None):
        self.run_dir = run_dir
        global _LOG_PATH
        _LOG_PATH = os.path.join(run_dir, "agent.log")
        self.blocked_path = os.path.join(run_dir, "blocked.json")
        self.opener = opener or _default_opener
        self.lister = lister or _default_lister
        self.connector = connector or self._default_connect
        self._lock = threading.Lock()
        self.handles: dict[str, Handle] = {}
        self.blocked: dict[str, dict] = {}
        self._load_blocked()

    @staticmethod
    def _default_connect(host: str, port: int):
        sock = socket.create_connection((host, port), timeout=3.0)
        sock.settimeout(0.5)
        return sock

    # ---- 禁用表 ----
    def _load_blocked(self) -> None:
        try:
            with open(self.blocked_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            blocked = data.get("blocked") or {}
            self.blocked = {str(k).upper(): dict(v or {}) for k, v in blocked.items()}
        except FileNotFoundError:
            self.blocked = {}
        except (OSError, ValueError):
            # 契约：加载失败按"全部未禁用"处理，避免锁死
            self.blocked = {}

    def _save_blocked(self) -> None:
        atomic_write_json(self.blocked_path, {"version": 1, "blocked": self.blocked})

    # ---- 视图 ----
    def ports(self) -> dict:
        present = {item["com"]: item for item in self.lister()}
        owners = {}
        for handle in self.handles.values():
            owners[handle.com] = (handle.id, handle.port_id)
        ports = []
        for com in sorted(set(present) | set(self.blocked), key=lambda c: int(c[3:])):
            owner = owners.get(com)
            ports.append({
                "com": com,
                "present": com in present,
                "device": (present.get(com) or {}).get("device", ""),
                "blocked": com in self.blocked,
                "owner": owner[0] if owner else None,
                "port_id": owner[1] if owner else None,
            })
        return {"contract_version": CONTRACT_VERSION, "ports": ports,
                "blocked": sorted(self.blocked)}

    def handles_view(self) -> dict:
        return {"contract_version": CONTRACT_VERSION,
                "handles": [h.view() for h in self.handles.values()]}

    def blocked_view(self) -> dict:
        return {"contract_version": CONTRACT_VERSION, "blocked": dict(self.blocked)}

    # ---- 动作 ----
    def open(self, body: dict) -> dict:
        com = _norm_com(body.get("com"))
        params = _norm_params(body)
        try:
            data_port = int(body.get("data_port"))
        except (TypeError, ValueError):
            raise AgentError("BAD_PARAMS", "data_port 不是整数") from None
        if not 1 <= data_port <= 65535:
            raise AgentError("BAD_PARAMS", "data_port 超范围：%s" % data_port)
        host = str(body.get("data_host") or "127.0.0.1")
        if host != "127.0.0.1":
            raise AgentError("BAD_PARAMS", "data_host 固定 127.0.0.1", {"got": host})
        port_id = str(body.get("port_id") or com)

        with self._lock:
            if com in self.blocked:
                raise AgentError("COM_BLOCKED", "%s 已被禁用：%s"
                                 % (com, (self.blocked[com].get("reason") or "")),
                                 {"blocked": self.blocked[com]})
            for handle in self.handles.values():
                if handle.com == com:
                    raise AgentError("COM_BUSY", "%s 已被 handle %s 持有"
                                     % (com, handle.id), {"owner": handle.id})
            present = {item["com"] for item in self.lister()}
            if present and com not in present:
                raise AgentError("COM_ABSENT", "系统里没有 %s" % com,
                                 {"present": sorted(present)})
            try:
                serial_obj = self.opener(com, params)
            except Exception as exc:  # noqa: BLE001
                code = _classify_open_error(exc)
                raise AgentError(code, "打开 %s 失败：%s" % (com, exc)) from None
            try:
                sock = self.connector(host, data_port)
            except OSError as exc:
                try:
                    serial_obj.close()
                except Exception:  # noqa: BLE001
                    pass
                raise AgentError("BAD_PARAMS", "连不上 WSL 数据口 %s:%s：%s"
                                 % (host, data_port, exc)) from None
            handle = Handle("h-" + uuid.uuid4().hex[:4], com, port_id, params, serial_obj, sock)
            handle.set_opener(self.opener)
            self.handles[handle.id] = handle
            handle.start_pumps()
        return {"contract_version": CONTRACT_VERSION, "handle": handle.id, "com": com,
                "data_port": data_port, "data_host": "127.0.0.1"}

    def close(self, handle_id: str) -> dict:
        with self._lock:
            handle = self.handles.pop(handle_id, None)
        if handle is None:
            return {"contract_version": CONTRACT_VERSION, "handle": handle_id,
                    "com": "", "closed": False}
        handle.close()
        return {"contract_version": CONTRACT_VERSION, "handle": handle_id,
                "com": handle.com, "closed": True}

    def baud(self, handle_id: str, body: dict) -> dict:
        params = _norm_params(body)
        with self._lock:
            handle = self.handles.get(handle_id)
            if handle is None:
                raise AgentError("HANDLE_INVALID", "handle 不存在：%s" % handle_id)
            # 与泵线程互斥：拿 io_lock 再关开，旧读线程压在旧句柄上的 read 最多等一个超时周期
            with handle.io_lock:
                try:
                    handle.serial.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    handle.serial = self.opener(handle.com, params)
                except Exception as exc:  # noqa: BLE001
                    code = _classify_open_error(exc)
                    self.handles.pop(handle_id, None)
                    raise AgentError(code, "重开 %s 失败：%s" % (handle.com, exc)) from None
                handle.params = dict(params)
            handle.reopen_count += 1
            agent_log("%s %s baud→%d 重开完成（改速第 %d 次）" %
                      (handle.id, handle.com, params["baudrate"], handle.reopen_count))
        return {"contract_version": CONTRACT_VERSION, "handle": handle_id,
                "com": handle.com, "baudrate": params["baudrate"]}

    def block(self, body: dict, by: str = "dashboard") -> dict:
        com = _norm_com(body.get("com"))
        reason = str(body.get("reason") or "")
        closed = ""
        with self._lock:
            # 契约红线：先落盘禁用，再关 COM
            self.blocked[com] = {"reason": reason, "blocked_at": now_iso(), "by": by}
            self._save_blocked()
            for handle_id, handle in list(self.handles.items()):
                if handle.com != com:
                    continue
                closed = handle_id
                self.handles.pop(handle_id, None)
                handle.close()
        return {"contract_version": CONTRACT_VERSION, "com": com, "blocked": True,
                "closed_handle": closed}

    def unblock(self, body: dict) -> dict:
        com = _norm_com(body.get("com"))
        with self._lock:
            self.blocked.pop(com, None)
            self._save_blocked()
        return {"contract_version": CONTRACT_VERSION, "com": com, "blocked": False}


def _classify_open_error(exc: Exception) -> str:
    text = str(exc).lower()
    if "拒绝访问" in text or "permissionerror" in text or "access is denied" in text:
        return "COM_BUSY"
    if "找不到" in text or "filenotfound" in text or "could not open port" in text:
        return "COM_ABSENT"
    return "BAD_PARAMS"


# ---------------------------------------------------------------- HTTP 分发

def _is_loopback(client_addr) -> bool:
    addr = str(client_addr or "").strip()
    if not addr:
        return False
    if addr.startswith("::ffff:"):
        addr = addr[7:]
    return addr == "127.0.0.1" or addr == "::1"


def dispatch(agent: SerialAgent, method: str, path: str, body: dict | None,
             client_addr: str = "") -> tuple:
    """返回 (http_status, payload)。payload 已带 contract_version。"""
    body = body or {}
    try:
        if path == "/api/v1/agent/ports" and method == "GET":
            return 200, agent.ports()
        if path == "/api/v1/agent/handles" and method == "GET":
            return 200, agent.handles_view()
        if path == "/api/v1/agent/blocked" and method == "GET":
            return 200, agent.blocked_view()
        if path == "/api/v1/agent/open" and method == "POST":
            return 200, agent.open(body)
        if path == "/api/v1/agent/block" and method == "POST":
            if not _is_loopback(client_addr):
                raise AgentError("FORBIDDEN", "block 只接受回环来源", {"client": client_addr})
            return 200, agent.block(body)
        if path == "/api/v1/agent/unblock" and method == "POST":
            if not _is_loopback(client_addr):
                raise AgentError("FORBIDDEN", "unblock 只接受回环来源", {"client": client_addr})
            return 200, agent.unblock(body)
        m = re.match(r"^/api/v1/agent/handles/([^/]+)/(close|baud)$", path)
        if m:
            handle_id, action = m.group(1), m.group(2)
            if action == "close" and method == "POST":
                return 200, agent.close(handle_id)
            if action == "baud" and method == "POST":
                return 200, agent.baud(handle_id, body)
        raise AgentError("BAD_PARAMS", "未知端点：%s %s" % (method, path))
    except AgentError as exc:
        return exc.http, {"ok": False,
                          "error": {"code": exc.code, "message": exc.message,
                                    "detail": exc.detail}}
    except Exception as exc:  # noqa: BLE001 不让一个口把宿主带崩
        return 500, {"ok": False, "error": {"code": "AGENT_INTERNAL", "message": str(exc),
                                           "detail": None}}
