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
_LOG_OPENED_AT = ""


def agent_log(msg: str) -> None:
    """8766 进程内中继的专用日志：泵线程事件与计数都落文件，不再只有 last_error。"""
    global _LOG_HANDLE
    try:
        if not _LOG_PATH:
            return
        # _LOG_PATH 换了（新 SerialAgent 实例/新 run_dir）必须换文件句柄，
        # 否则日志写进上一个实例的文件（2026-12-15 实测在测试里踩到）
        if _LOG_HANDLE is None or _LOG_OPENED_AT != _LOG_PATH:
            if _LOG_HANDLE is not None:
                try:
                    _LOG_HANDLE.close()
                except Exception:  # noqa: BLE001
                    pass
                globals()["_LOG_HANDLE"] = None
            os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
            globals()["_LOG_HANDLE"] = open(_LOG_PATH, "a", encoding="utf-8")
            globals()["_LOG_OPENED_AT"] = _LOG_PATH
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

    # 读等待 10ms（0056 P7，2026-12-15）：pyserial read 凑不满字节数会等到
    # 超时才返回，等待值就是每笔往返的固定尾延迟——原 0.2s 让 XMODEM 每块
    # 白等 0.2s（实测 3.4 KB/s）。10ms 级转发，代价只是读循环唤醒频率。
    _READ_WAIT_S = 0.01
    return serial.Serial(
        port=com,
        baudrate=params["baudrate"],
        bytesize=params["bytesize"],
        parity=params["parity"],
        stopbits=params["stopbits"],
        timeout=_READ_WAIT_S,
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
        self.revive_count = 0
        #: 连续「自愈成功但泵随即又死、期间无任何流量」计数（盲测 2026-12-15）：
        #: COM 在、设备永远读失败时，重开每次都成功、泵每次都秒死，
        #: 无限 1 秒一次白复活——连续 5 次无流量就释放，交 supervisor 按契约重试
        self.fruitless_revives = 0
        self._last_rx_tx = (0, 0)
        #: 泵线程自然退出（非人工 close）时置位，看门狗据此决定就地重开或释放
        self.dead = False
        #: 对端（WSL 数据连接）一侧已断：释放句柄，不尝试重开
        self.tcp_dead = False
        self.closed_intentionally = False
        self._opener = None
        self._lister = None
        self._release_cb = None
        self.io_lock = threading.Lock()  # 泵 I/O 与关开串口（baud/自检）互斥

    def set_opener(self, opener) -> None:
        self._opener = opener

    def set_lister(self, lister) -> None:
        self._lister = lister

    def set_release_cb(self, release_cb) -> None:
        self._release_cb = release_cb

    def start_pumps(self) -> None:
        self.threads = [
            threading.Thread(target=self._read_com, name="com->tcp-%s" % self.com, daemon=True),
            threading.Thread(target=self._write_com, name="tcp->com-%s" % self.com, daemon=True),
        ]
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, name="watchdog-%s" % self.com, daemon=True)
        for th in self.threads:
            th.start()
        self._watchdog_thread.start()

    def _read_com(self) -> None:
        stop = self.stop  # 只碰自己这一代的 stop：换代重开后老泵随旧 Event 一起结束
        # 连续「读失败→重开成功」计数放循环外：continue 不清零，≥2 升级交看门狗
        reopen_streak = 0
        while not stop.is_set():
            try:
                with self.io_lock:
                    data = self.serial.read(4096)
            except Exception as exc:  # noqa: BLE001 串口拔了会抛各种
                self.last_error = "读串口失败：%s" % exc
                if self._reopen_serial():
                    reopen_streak += 1
                    if reopen_streak >= 2:
                        # 盲测发现（2026-12-15）：重开成功但 read 仍立刻抛错时，
                        # continue 形成无退避紧循环（实测 3 秒重开 38 万次）。
                        # 交给看门狗按 1s 节奏重试，30s 救不回就释放。
                        self.dead = True
                        break
                    time.sleep(0.05)
                    continue
                reopen_streak = 0
                # 就地重开失败（COM 大概率消失）：交给看门狗按退避重试，
                # COM 回来就原地续命，回不来就释放句柄，让 WSL 侧按契约重开
                self.dead = True
                break
            reopen_streak = 0
            if data:
                self.rx_bytes += len(data)
                self._log_stat()
            try:
                self.sock.sendall(data)
            except OSError as exc:
                self.last_error = "写 TCP 失败：%s" % exc
                self.tcp_dead = True
                self.dead = True
                break
        stop.set()


    def _write_com(self) -> None:
        self.sock.settimeout(0.5)
        reopen_streak = 0
        stop = self.stop  # 只碰自己这一代的 stop：换代重开后老泵随旧 Event 一起结束
        while not stop.is_set():
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as exc:
                self.last_error = "读 TCP 失败：%s" % exc
                self.tcp_dead = True
                self.dead = True
                break
            if not data:
                self.last_error = "对端数据连接已关闭（EOF）"
                self.tcp_dead = True
                self.dead = True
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
                    reopen_streak += 1
                    if reopen_streak >= 2:
                        self.dead = True
                        break
                    time.sleep(0.05)
                    continue
                reopen_streak = 0
                self.dead = True
                break
            reopen_streak = 0
        stop.set()

    def _watchdog(self) -> None:
        """泵死了不装活：能就地重开就续命，COM 没了就释放句柄。

        2026-12-15 缺口（0056 P4）：设备断电/复位/USB 重枚举后泵线程退出，
        但 TCP 不断、句柄不放——WSL 侧看到的是「假活」，最长 300 s 才被
        假活判据拆掉，期间只能手工 bridge/stop+start。
        """
        while not self.closed_intentionally:
            if not self.dead:
                time.sleep(0.5)
                continue
            self._revive_or_release()

    def _revive_or_release(self) -> None:
        self.dead = False  # 本轮由看门狗接管
        if self.tcp_dead:
            self._release("对端数据连接已断开")
            return
        deadline = time.time() + 30.0
        absent_streak = 0
        # 判据只看 closed_intentionally：泵退出本来就置 stop，别拿它挡自愈
        while not self.closed_intentionally and time.time() < deadline:
            if self._com_present():
                absent_streak = 0
                if self.closed_intentionally:
                    return
                if self._reopen_serial():
                    if self.closed_intentionally:
                        # 盲测发现（2026-12-15）：close() 与看门狗赛跑——close
                        # 返回后不许复活泵，也不许把新开的 serial 留在门外
                        try:
                            self.serial.close()
                        except Exception:  # noqa: BLE001
                            pass
                        return
                    self._restart_pumps()
                    self.revive_count += 1
                    if (self.rx_bytes, self.tx_bytes) == self._last_rx_tx:
                        self.fruitless_revives += 1
                    else:
                        self.fruitless_revives = 0
                    self._last_rx_tx = (self.rx_bytes, self.tx_bytes)
                    if self.fruitless_revives >= 5:
                        self._release("连续 %d 次自愈后无任何流量，释放句柄交还重开"
                                      % self.fruitless_revives)
                        return
                    agent_log("%s %s 看门狗自愈重开成功（第 %d 次，rx=%d tx=%d）" %
                              (self.id, self.com, self.revive_count,
                               self.rx_bytes, self.tx_bytes))
                    return
            else:
                absent_streak += 1
                if absent_streak >= 3:
                    self._release("COM 已从系统消失（连续 %d 次查无）" % absent_streak)
                    return
            time.sleep(1.0)
        if not self.closed_intentionally:
            self._release("自愈 30 秒未成功，释放句柄交还重开")

    def _com_present(self) -> bool:
        try:
            return any(item.get("com") == self.com for item in (self._lister or list)())
        except Exception:  # noqa: BLE001 枚举失败不当作「口没了」
            return True

    def _restart_pumps(self) -> None:
        if self.closed_intentionally:
            return
        # 上一轮泵退出时置了 stop，不清新泵一进循环就退（与 supervisor 重开同坑）
        self.stop = threading.Event()
        self.threads = [
            threading.Thread(target=self._read_com, name="com->tcp-%s" % self.com, daemon=True),
            threading.Thread(target=self._write_com, name="tcp->com-%s" % self.com, daemon=True),
        ]
        for th in self.threads:
            th.start()

    def _release(self, reason: str) -> None:
        """句柄作废：关 TCP（WSL 转发线程当场感知）、从持有表移除、落账。"""
        self.closed_intentionally = True
        agent_log("%s %s 释放句柄：%s（rx=%d tx=%d reopen=%d revive=%d）" %
                  (self.id, self.com, reason, self.rx_bytes, self.tx_bytes,
                   self.reopen_count, self.revive_count))
        if self._release_cb is not None:
            try:
                self._release_cb(self.id)
            except Exception:  # noqa: BLE001
                pass
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            self.serial.close()
        except Exception:  # noqa: BLE001
            pass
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
        self.closed_intentionally = True
        self.stop.set()
        for th in self.threads:
            if th is not threading.current_thread():
                th.join(timeout=1.5)
        self.threads = []
        if getattr(self, "_watchdog_thread", None) is not None and \
                self._watchdog_thread is not threading.current_thread():
            self._watchdog_thread.join(timeout=2.0)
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
                "dropped_bytes": self.dropped_bytes, "last_error": self.last_error,
                "revive_count": self.revive_count}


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
            handle.set_lister(self.lister)
            handle.set_release_cb(self._release_handle)
            self.handles[handle.id] = handle
            handle.start_pumps()
        return {"contract_version": CONTRACT_VERSION, "handle": handle.id, "com": com,
                "data_port": data_port, "data_host": "127.0.0.1"}

    def _release_handle(self, handle_id: str) -> None:
        with self._lock:
            self.handles.pop(handle_id, None)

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
        failed_handle = None
        failed_err = None
        with self._lock:
            handle = self.handles.get(handle_id)
            if handle is None:
                raise AgentError("HANDLE_INVALID", "handle 不存在：%s" % handle_id)
            # 与泵线程互斥：拿 io_lock 再关开，旧读线程压在旧句柄上的 read 最多等一个读等待周期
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
                    # 盲测发现（2026-12-15）：原实现把句柄从表里摘掉就抛错——
                    # TCP 不断、泵还活着、COM 还在被读线程反复重开，block 也关不掉
                    # 这个脱离持有表的句柄。收尾（关 TCP/停泵）挪到全局锁外做。
                    failed_handle = handle
                    failed_err = (code, exc)
                else:
                    handle.params = dict(params)
            if failed_handle is None:
                handle.reopen_count += 1
                agent_log("%s %s baud→%d 重开完成（改速第 %d 次）" %
                          (handle.id, handle.com, params["baudrate"], handle.reopen_count))
        if failed_handle is not None:
            failed_handle.close()
            code, exc = failed_err
            raise AgentError(code, "重开 %s 失败：%s" % (failed_handle.com, exc)) from None
        return {"contract_version": CONTRACT_VERSION, "handle": handle_id,
                "com": handle.com, "baudrate": params["baudrate"]}

    def block(self, body: dict, by: str = "dashboard") -> dict:
        com = _norm_com(body.get("com"))
        reason = str(body.get("reason") or "")
        victims = []
        with self._lock:
            # 契约红线：先落盘禁用，再关 COM
            self.blocked[com] = {"reason": reason, "blocked_at": now_iso(), "by": by}
            self._save_blocked()
            # 盲测发现（2026-12-15）：join 泵线程不能攥着全局锁——慢串口会把
            # 其它口的 open/block 一起堵住约 1 秒。先摘表，锁外收尾（与 close 同构）。
            victims = [h for h in list(self.handles.values()) if h.com == com]
            for handle in victims:
                self.handles.pop(handle.id, None)
        for handle in victims:
            handle.close()
        return {"contract_version": CONTRACT_VERSION, "com": com, "blocked": True,
                "closed_handle": victims[0].id if victims else ""}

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
