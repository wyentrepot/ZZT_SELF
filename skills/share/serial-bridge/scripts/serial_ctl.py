#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""serial_ctl.py — WSL 侧动态串口 supervisor。

取代 serial_bridge.py 的 wsl 端：配置一改只动对应口，其余口的 PTY、数据连接、
字节流都不中断。COM 的实际持有者变成 Windows 8766 里的串口代理（agent），
本进程只做三件事：

  1. 盯 config/serial_bridge.json（1s mtime），增删改只作用于对应口；
  2. 每轮 reconcile 查一次 agent/ports，据此决定开、关、重试；
  3. 每个口维护 数据监听 socket + PTY + /run/hplc/serial/<id> 软链 + 状态。

契约见 contract/contract.json（v1）。控制流 WSL -> 8766，数据流 Windows -> 127.0.0.1:<data_port>。

    python3 skills/share/serial-bridge/scripts/serial_ctl.py start --config config/serial_bridge.json
    python3 skills/share/serial-bridge/scripts/serial_ctl.py stop
    python3 skills/share/serial-bridge/scripts/serial_ctl.py status

环境变量：
    SERIAL_AGENT_HOST   宿主地址；缺省取默认路由网关
    SERIAL_AGENT_PORT   8766
    SERIAL_AGENT_TOKEN  令牌；缺省读 /mnt/c/Users/*/.wsl-control/token

退出码：0 正常；1 有口进 error/agent_down；2 用法错误；3 配置非法。
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import glob
import ipaddress
import json
import os
import pty
import re
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.request

CONTRACT_VERSION = 1
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
DEFAULT_STATUS = "/run/hplc/serial/status.json"
DEFAULT_LINK_DIR = "/run/hplc/serial"
PID_FILE = "/run/hplc/serial/serial_ctl.pid"
LOCK_FILE = "/run/hplc/serial/serial_ctl.lock"

# 契约里的退避表（ms）
BACKOFF = {
    "COM_ABSENT": (1000, 5000),
    "COM_BUSY": (2000, 2000),
    "AGENT_DOWN": (1000, 5000),
    "DATA_CHANNEL_TIMEOUT": (1000, 5000),
}
NO_RETRY = {"COM_BLOCKED", "BAD_PARAMS"}

#: 通道自检阈值（秒）：streaming 状态下连续这么久没有收到任何字节，判「假活」。
#:
#: 2026-12-04 实测改口径：原来取 60s，理由是「CCO/STA 日志口平时一直有输出」——
#: 这条前提当天就不成立。实测 cco-main 静默 155s、sta-main 静默 175s 期间端口
#: 完全正常（阈值临时放大后零重建，一恢复出字立刻继续计数）。
#: 60s 于是变成「每静默一分钟就把好好的口拆了重建一次」，而每拆一次：
#: - pts 号变，应用还握着旧句柄 → 报 `write failed: [Errno 5]`
#: - rx 计数归零，取证时看着像通道死了
#: 也就是说这个阈值本身在**制造**它要防的那个现象。
#:
#: 取 300s：比实测最长静默（175s）留出近一倍余量，仍能在可接受尺度上抓真死。
#: 「线程已退出」这类真死另由 _relay_dead 负责（秒级），不再靠这条长阈值兜。
RX_STALL_SECONDS = 300.0


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def iso_ceil(epoch: float) -> str:
    """把 mtime（浮点，带小数）按**向上取整到秒**转成本地 ISO。

    向上取整是为了让"载入时刻 >= 实际 mtime"：读状态的一方（工作台）按
    ``文件 mtime > 载入时刻`` 判过期，若这里向下截断，同一秒内的改动会被
    误判成过期。取整后未改动即恒为"未过期"，改动后必然"晚于载入时刻"。
    """
    if not epoch:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(epoch) + (1 if epoch % 1 else 0)))


def file_mtime_iso(path: str) -> str:
    try:
        return iso_ceil(os.path.getmtime(path))
    except OSError:
        return ""


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def atomic_write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _int_or(value, default: int) -> int:
    """配置值转 int，转不动就用默认——状态文件不能被一份坏配置炸掉
    （盲测 2026-12-15：bytesize 写成 "x" 时 status_payload 直接 ValueError）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- agent 客户端

class AgentError(Exception):
    """agent 返回的契约错误码，或本地判定（AGENT_DOWN）。"""

    def __init__(self, code: str, message: str = "", detail=None):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message
        self.detail = detail


def _gateway_host() -> str:
    try:
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True,
                             timeout=3, text=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        parts = line.split()
        if "via" in parts:
            return parts[parts.index("via") + 1]
    return ""


def _default_token() -> str:
    env = os.environ.get("SERIAL_AGENT_TOKEN")
    if env:
        return env.strip()
    for path in sorted(glob.glob("/mnt/c/Users/*/.wsl-control/token")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            continue
    return ""


class AgentClient:
    """8766 串口代理的 HTTP 客户端；一切失败都翻译成契约错误码。"""

    def __init__(self, host: str, port: int, token: str, timeout: float = 3.0):
        self.base = "http://%s:%d" % (host, port)
        self.token = token
        self.timeout = timeout

    def _call(self, method: str, path: str, payload=None) -> dict:
        url = self.base + path
        data = None
        headers = {"X-Host-Token": self.token}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                env = json.loads(exc.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                raise AgentError("AGENT_DOWN", "HTTP %s" % exc.code) from None
            err = (env or {}).get("error") or {}
            raise AgentError(err.get("code") or "BAD_PARAMS",
                             err.get("message") or ("HTTP %s" % exc.code),
                             err.get("detail"))
        except (urllib.error.URLError, OSError, socket.timeout) as exc:
            raise AgentError("AGENT_DOWN", "连不上 %s：%s" % (self.base, exc)) from None
        try:
            env = json.loads(body)
        except ValueError:
            raise AgentError("AGENT_DOWN", "响应不是 JSON") from None
        if not env.get("ok"):
            err = env.get("error") or {}
            raise AgentError(err.get("code") or "BAD_PARAMS",
                             err.get("message") or "", err.get("detail"))
        data = env.get("data") or {}
        version = data.get("contract_version")
        if version is not None and int(version) != CONTRACT_VERSION:
            raise AgentError("CONTRACT_VERSION_MISMATCH",
                             "agent=%s 本端=%s" % (version, CONTRACT_VERSION))
        return data

    def ports(self) -> dict:
        return self._call("GET", "/api/v1/agent/ports")

    def open(self, com: str, params: dict, data_port: int, port_id: str) -> dict:
        body = {"com": com, "data_port": data_port, "port_id": port_id}
        body.update(params)
        return self._call("POST", "/api/v1/agent/open", body)

    def close(self, handle: str) -> dict:
        return self._call("POST", "/api/v1/agent/handles/%s/close" % handle, {})

    def baud(self, handle: str, baudrate: int) -> dict:
        return self._call("POST", "/api/v1/agent/handles/%s/baud" % handle,
                          {"baudrate": baudrate})


# ---------------------------------------------------------------- 单个端口会话

class PortSession:
    """一个口的运行态：监听 socket、PTY、软链、计数、退避。"""

    KEEP_FIELDS = ("id", "label", "windows_com", "physical")

    def __init__(self, spec: dict, link_dir: str):
        self.spec = spec
        self.id = spec["id"]
        self.link_dir = link_dir
        self.state = "idle"
        self.link = os.path.join(link_dir, self.id)
        self.listen: socket.socket | None = None
        self.sock: socket.socket | None = None
        self.master_fd: int | None = None
        self.slave_fd: int | None = None
        self.pts = ""
        self.handle = ""
        self.data_port = 0
        self.rx_bytes = 0
        #: 最近一次真的收到字节的时刻（单调时钟）。通道自检用它判断「说连着但没数据」。
        self.last_rx_at = 0.0
        self.tx_bytes = 0
        self.dropped_bytes = 0
        self.last_error = ""
        self.last_error_code = ""
        self.last_error_at = ""
        self.retry_at = 0.0
        self.retry_delay = 0
        self.desired_baud = int(spec.get("baudrate") or 115200)
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self._baud_map: dict[int, int] | None = None

    # ---- 状态机小工具 ----
    def fail(self, code: str, message: str = "") -> None:
        self.state = {
            "COM_BLOCKED": "blocked",
            "COM_ABSENT": "absent",
            "COM_BUSY": "busy",
            "AGENT_DOWN": "agent_down",
        }.get(code, "error")
        self.last_error_code = code
        self.last_error = message or code
        self.last_error_at = now_iso()
        first, top = BACKOFF.get(code, (0, 0))
        if code in NO_RETRY or not first:
            self.retry_at = 0.0
            self.retry_delay = 0
        else:
            self.retry_delay = first if self.retry_delay < first else min(self.retry_delay * 2, top)
            self.retry_at = time.time() + self.retry_delay / 1000.0

    def clear_error(self) -> None:
        self.last_error = ""
        self.last_error_code = ""
        self.last_error_at = ""
        self.retry_at = 0.0
        self.retry_delay = 0

    # ---- PTY ----
    def open_pty(self, baud: int) -> None:
        self.master_fd, self.slave_fd = pty.openpty()
        attrs = termios.tcgetattr(self.slave_fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
        speed = getattr(termios, "B%d" % baud, termios.B115200)
        attrs[4] = speed
        attrs[5] = speed
        termios.tcsetattr(self.slave_fd, termios.TCSANOW, attrs)
        self.pts = os.ttyname(self.slave_fd)
        os.makedirs(self.link_dir, exist_ok=True)
        try:
            if os.path.islink(self.link) or os.path.exists(self.link):
                os.unlink(self.link)
        except OSError:
            pass
        os.symlink(self.pts, self.link)

    def _termios_baud(self) -> dict:
        if self._baud_map is None:
            mapping = {}
            for name in dir(termios):
                if name.startswith("B") and name[1:].isdigit():
                    mapping[getattr(termios, name)] = int(name[1:])
            self._baud_map = mapping
        return self._baud_map

    def set_pty_baud(self, baud: int) -> None:
        """按配置把 PTY 速率改掉，触发 watch_termios 去让 Windows 重开 COM。

        配置里改了 baudrate 时用这条：与"应用自己改 PTY"完全同一条链路，
        不拆会话、不影响其它口。设不上就让 watch 下一轮再试。
        """
        if self.slave_fd is None:
            return
        speed = self._termios_baud().items()
        target = None
        for code, rate in speed:
            if rate == int(baud):
                target = code
                break
        if target is None:
            log("%s PTY 不支持速率 %d，保持原值" % (self.id, baud))
            return
        attrs = termios.tcgetattr(self.slave_fd)
        attrs[4] = attrs[5] = target
        termios.tcsetattr(self.slave_fd, termios.TCSANOW, attrs)

    def current_pty_baud(self) -> int:
        """应用在 PTY 上改的速率；读不到就返回 0。"""
        if self.slave_fd is None:
            return 0
        try:
            attrs = termios.tcgetattr(self.slave_fd)
        except (OSError, termios.error):
            return 0
        return self._termios_baud().get(attrs[4], 0)

    # ---- 数据泵 ----
    def relay(self) -> None:
        sock = self.sock
        master = self.master_fd
        stop = self.stop  # 只碰自己这一代的 stop：重开会换新 Event，老线程不许碰新的
        if sock is None or master is None:
            return
        sock.setblocking(False)
        while not stop.is_set():
            try:
                readable, _, _ = select.select([sock, master], [], [], 0.5)
            except (OSError, ValueError):
                break
            if sock in readable:
                try:
                    data = sock.recv(65536)
                except (BlockingIOError, InterruptedError):
                    data = None
                except OSError:
                    break
                if data == b"":
                    # 2026-12-15 修 EOF 空转（0056 P4）：对端关了数据连接后 recv
                    # 恒返回 b""，原实现把 b"" 当「没数据」继续转圈——线程不退出
                    # （_relay_dead 看不见）、口一直假活，还烧 CPU。EOF 必须退出。
                    self.last_error = "对端数据连接已关闭（EOF）"
                    break
                if data:
                    self.rx_bytes += len(data)
                    self.last_rx_at = time.monotonic()
                    try:
                        os.write(master, data)
                    except OSError as exc:
                        # 写 PTY 失败是「通道死了」的信号，但原来只记 dropped 就
                        # break，state 仍留 streaming，上层只能看到 EIO。这里把
                        # 原因写进 last_error，主循环的 _relay_dead 会据此拆口重建。
                        self.dropped_bytes += len(data)
                        self.last_error = "写 PTY 失败（%s）：%s" % (type(exc).__name__, exc)
                        break
            if master in readable:
                try:
                    data = os.read(master, 65536)
                except (BlockingIOError, InterruptedError):
                    data = b""
                except OSError:
                    break
                if data:
                    self.tx_bytes += len(data)
                    try:
                        sock.sendall(data)
                    except OSError:
                        break
        stop.set()

    def watch_termios(self, on_change) -> None:
        """应用改 PTY 速率时通知 Windows 重开 COM（契约 baud 端点）。"""
        fd = self.slave_fd  # 老线程只盯自己这一代；通道被回收/重建就退出
        stop = self.stop  # 同 relay：老线程不许碰新 Event
        while not stop.wait(0.25):
            if self.slave_fd is not fd:
                return
            baud = self.current_pty_baud()
            if baud and baud != self.desired_baud:
                on_change(self, baud)

    # ---- 拆除 ----
    def teardown(self) -> None:
        self.stop.set()
        for th in self.threads:
            if th is not threading.current_thread():
                th.join(timeout=1.0)
        self.threads = []
        for attr in ("sock", "listen"):
            s = getattr(self, attr)
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
                setattr(self, attr, None)
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self.slave_fd is not None:
            try:
                os.close(self.slave_fd)
            except OSError:
                pass
            self.slave_fd = None
        self.pts = ""
        try:
            if os.path.islink(self.link):
                os.unlink(self.link)
        except OSError:
            pass
        self.handle = ""
        self.data_port = 0


# ---------------------------------------------------------------- supervisor

class Supervisor:
    def __init__(self, config_path: str, agent: AgentClient, status_path: str | None = None,
                 link_dir: str | None = None, clock=time.time):
        self.config_path = config_path
        self.agent = agent
        self.clock = clock
        self.sessions: dict[str, PortSession] = {}
        self.agent_state = "unknown"
        self.agent_error = ""
        self.started_at = now_iso()
        self._cfg = {}
        self._cfg_mtime = 0.0
        #: 本次生效的配置是**什么时候载入**的（本地 ISO，秒精度）。
        #: 与 ``started_at`` 分开记：桥每秒热加载配置，改动当场生效，
        #: 拿进程启动时刻当基准会把"改过配置"永久误判成"还在用旧配置"。
        self._cfg_loaded_at = ""
        self._status_path = status_path or DEFAULT_STATUS
        self._link_dir = link_dir or DEFAULT_LINK_DIR
        self._stopping = False
        #: 最近一次拆除：{port, reason, at}（排查重建原因用）
        self._recent_teardown = None
        self._lock = threading.Lock()
        self._baud_queue: list[tuple[str, str, int]] = []
        self.accept_timeout = 8.0  # agent 打开后多久内必须回连数据口

    # ---- 配置 ----
    def load_config(self, force: bool = False) -> dict:
        try:
            mtime = os.path.getmtime(self.config_path)
        except OSError:
            mtime = 0.0
        if not force and mtime == self._cfg_mtime and self._cfg:
            return self._cfg
        with open(self.config_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        ports = []
        for item in cfg.get("ports") or []:
            pid = str(item.get("id") or "").strip()
            if not ID_RE.match(pid):
                raise ValueError("端口 id 非法：%r" % item.get("id"))
            ports.append(item)
        cfg["ports"] = ports
        self._cfg = cfg
        self._cfg_mtime = mtime
        # 记「这一份配置是什么时候生效的」：热加载成功的当场更新，
        # 状态文件据此自报新鲜度，不再让读方退回进程启动时刻去猜。
        self._cfg_loaded_at = iso_ceil(mtime) or now_iso()
        self._status_path = (cfg.get("wsl") or {}).get("status_file") or self._status_path
        self._link_dir = (cfg.get("wsl") or {}).get("link_dir") or self._link_dir
        return cfg

    def enabled_ports(self) -> dict:
        return {p["id"]: p for p in (self._cfg.get("ports") or []) if p.get("enabled")}

    @staticmethod
    def _com_changed(sess, spec: dict) -> bool:
        """本口的 Windows COM 是否与当前会话持有的那个不同。

        只比 COM：波特率有单独的热切换链路（PTY termios → 控制口 →
        Windows 重开），不靠拆会话；label/note 之类更不影响通道。
        """
        held = str((sess.spec or {}).get("windows_com") or "").strip().upper()
        want = str(spec.get("windows_com") or "").strip().upper()
        return bool(held) and bool(want) and held != want

    @staticmethod
    def _rx_stalled(sess) -> bool:
        """streaming 且连续 RX_STALL_SECONDS 没收到任何字节 → 判通道假活。"""
        if sess.state != "streaming" or not sess.last_rx_at:
            return False
        return (time.monotonic() - sess.last_rx_at) > RX_STALL_SECONDS

    @staticmethod
    def _relay_dead(sess) -> bool:
        """转发线程已退出但会话仍标 streaming → 通道已死（2026-12-04）。

        为什么必须单独判（实测：simcon 反复 open/close 后报
        ``write failed: [Errno 5] Input/output error``）——
        relay 里任何一次 ``os.write(master, …)`` 失败都会 ``break`` 退出整个线程
        并置 stop，**而 sess.state 仍停在 streaming**。之后：
        - 桥自检看不到问题（state=streaming、last_error 空）；
        - 上层写进来的数据没人往 PTY 转发，应用侧表现为 EIO / 写不进去；
        - 只有 disable→enable 换一对 PTY 才恢复（正是他用的手法）。

        ``_rx_stalled`` 判的是「没有数据进来」，而这里判的是「转发线程本身没了」：
        Windows 侧没数据时 rx_stalled 也会命中，但从没起过 relay（或已退出）时
        必须靠这一条。两条互补，缺一条就有一类假活漏网。
        """
        if sess.state != "streaming":
            return False
        relay = None
        for th in getattr(sess, "threads", []) or []:
            if str(getattr(th, "name", "")).startswith("relay-"):
                relay = th
                break
        # 没有 relay 线程记录：不能凭空判死（老代码/未起线程的会话放过）
        if relay is None:
            return False
        return not relay.is_alive()

    # ---- reconcile ----
    @staticmethod
    def _link_ok(sess: PortSession) -> bool:
        """软链现在是否指向本会话的 pts。"""
        if not sess.pts:
            return False
        try:
            return os.readlink(sess.link) == sess.pts
        except OSError:
            return False

    def _ensure_link(self, sess: PortSession) -> None:
        """软链在不在、指得对不对；不对就补一条。

        2026-12-08 实测缺口：软链被外部删掉之后，``streaming`` 的口**永远不会**
        重建它——主循环只对 non-streaming 的口调 ``_open``，而 ``_open`` 才建软链。
        于是状态一直报 ``streaming``、``link`` 字段还写着那个路径，应用一打开就是
        ``No such file``。当天台架四条软链里少了两条，就是这么来的。

        这里只做「补名字」，不拆会话：PTY 和 pts 都还活着，重建软链对收发零影响。
        """
        want = sess.pts
        if not want:
            return
        try:
            current = os.readlink(sess.link)
        except OSError:
            current = None
        if current == want:
            return
        try:
            os.makedirs(sess.link_dir, exist_ok=True)
            if os.path.islink(sess.link) or os.path.exists(sess.link):
                os.unlink(sess.link)
            os.symlink(want, sess.link)
            log("%s 软链%s，已补回 → %s"
                % (sess.id, "缺失" if current is None else "指向 %r 不对" % current, want))
        except OSError as exc:
            log("%s 软链补建失败：%r" % (sess.id, exc))

    def reconcile(self) -> None:
        cfg = self.load_config()
        wanted = {p["id"]: p for p in cfg["ports"] if p.get("enabled")}
        try:
            snapshot = self.agent.ports()
            self.agent_state = "up"
            self.agent_error = ""
        except AgentError as exc:
            self.agent_state = "version_mismatch" if exc.code == "CONTRACT_VERSION_MISMATCH" else "down"
            self.agent_error = "%s: %s" % (exc.code, exc.message)
            snapshot = None
        ports_view = {}
        if snapshot is not None:
            for item in snapshot.get("ports") or []:
                ports_view[str(item.get("com") or "").upper()] = item

        # 关掉不再需要的
        for pid in list(self.sessions):
            spec = wanted.get(pid)
            if spec is None:
                self._teardown(pid, "idle", "")
                continue
            sess = self.sessions[pid]
            com = str(spec.get("windows_com") or "").upper()
            if sess.state != "streaming":
                # blocked/error 等状态不再重复拆（盲测发现 2026-12-15：blocked
                # 会话每轮被拆一次又被放回，再被 _open 反复撞 409）；恢复交给第二段
                continue
            if snapshot is not None and com in ports_view and ports_view[com].get("blocked"):
                self._teardown(pid, "blocked", "COM_BLOCKED")
                continue
            if sess.state == "streaming":
                # COM 改了要重开（2026-12-02）：原来这里无条件 continue，只把新
                # spec 存到 sess.spec 上就完事，而 spec 只在下次 _open 时读——正在
                # streaming 的口永远轮不到下次，于是"配置里换了 COM、桥还抱着旧口"，
                # 状态里显示的 windows_com 还是新的，极具欺骗性。换口必须真拆真开。
                if self._com_changed(sess, spec):
                    self._teardown(pid, "idle", "", reason="COM_CHANGED")
                    continue
                # 通道自检（2026-12-02）：说是 streaming、实际长时间零字节 →
                # 通道已假活，主动拆了重建。不这么做的后果：桥一直报正常，
                # 上层（含人）会把无数据误判成协议/接线/固件问题。
                if self._rx_stalled(sess):
                    self._teardown(pid, "idle", "", reason="RX_STALLED")
                    continue
                # 转发线程已死（2026-12-04 实测：写失败即 break 退出，state 仍
                # streaming，上层写进来报 EIO）。必须拆了重建，否则这个口永远假活。
                if self._relay_dead(sess):
                    self._teardown(pid, "idle", "", reason="RELAY_DEAD")
                    continue
                # 软链自检（2026-12-08）：名字被删/指错就补回来，否则口「看着
                # 正常、打不开」。放在各项拆除判定之后，避免刚拆完又补。
                self._ensure_link(sess)
                # 没换口也要把新 spec 带过去（2026-12-02）：原来只在 _open 时赋值，
                # streaming 的口拿不到新配置，只改波特率时会话里还是旧值。
                sess.spec = spec
                want_baud = int(spec.get("baudrate") or 0)
                if want_baud and want_baud != sess.desired_baud:
                    # 配置里换了速率：走与"应用改 PTY"同一条链路（termios → 控制口
                    # → Windows 重开 COM），不拆会话，其余口不受影响。desired_baud
                    # 由 drain_baud 在真正改成功后更新，这里不抢着改。
                    try:
                        sess.set_pty_baud(want_baud)
                    except Exception as exc:  # noqa: BLE001 - 设不上就交给 watch 下一轮
                        log("%s 按配置改速率 %d 失败：%r" % (pid, want_baud, exc))

        if self.agent_state != "up":
            for pid, spec in wanted.items():
                sess = self.sessions.get(pid)
                if sess is not None:
                    sess.state = "agent_down"
                    sess.last_error_code = "AGENT_DOWN"
                    sess.last_error = self.agent_error
                continue
            return

        for pid, spec in wanted.items():
            sess = self.sessions.get(pid)
            if sess is not None and sess.state in ("streaming", "opening"):
                continue
            if sess is not None and sess.state == "blocked":
                com = str(spec.get("windows_com") or "").upper()
                if snapshot is not None and com in ports_view and ports_view[com].get("blocked"):
                    continue  # 契约：COM_BLOCKED 不重试，直到禁用表里消失
                sess.clear_error()  # 解禁了：恢复重开（2026-12-15 盲测发现补的恢复路径）
                sess.state = "idle"
            if sess is not None and sess.retry_at and self.clock() < sess.retry_at:
                continue
            self._open(pid, spec)

    def _open(self, pid: str, spec: dict) -> None:
        com = str(spec.get("windows_com") or "").upper()
        sess = self.sessions.get(pid)
        if sess is None:
            sess = PortSession(spec, self._link_dir)
            self.sessions[pid] = sess
        sess.spec = spec
        # 复用会话重开前，先收掉上一轮的通道残留（2026-12-15）：旧 fd 不收，
        # 旧 relay 挂着已关的 fd 空转、新口开出来 fd 泄漏、老 watch 线程越积越多。
        # 只关通道资源，不动 stop（下一行才重置，新 relay 才能活）。
        self._recycle_channel(sess)
        # 参数先于 opening 组装（盲测发现 2026-12-15）：配置里 bytesize 之类
        # 写成非数字时，原实现已置 opening 再抛 ValueError，这个口从此永远
        # 卡在 opening 被跳过，配置修好也不重试。现在置 error 如实上报，
        # 配置修好后下一轮自动重开。
        try:
            params = {
                "baudrate": int(spec.get("baudrate") or 115200),
                "bytesize": int(spec.get("bytesize") or 8),
                "parity": str(spec.get("parity") or "N").upper(),
                "stopbits": int(spec.get("stopbits") or 1),
            }
        except (TypeError, ValueError) as exc:
            sess.state = "error"
            sess.last_error_code = "BAD_PARAMS"
            sess.last_error = "配置参数非法：%s" % exc
            sess.last_error_at = now_iso()
            sess.retry_at = 0.0
            log("%s 配置参数非法：%r" % (pid, exc))
            return
        sess.state = "opening"
        # 复用同一个 PortSession 重开时，必须把 stop 清掉（2026-12-04）。
        # 上一轮的 relay 退出时置了 stop；不清就重开，新起的 relay 一进循环
        # 就看见 stop 已置、立刻退出，_relay_dead 随即判死 → 每秒拆建一次，
        # pts 号反复变化、rx 计数反复归零（实测踩到）。
        sess.stop = threading.Event()
        sess.desired_baud = params["baudrate"]
        listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listen.bind(("127.0.0.1", 0))
            listen.listen(1)
            listen.settimeout(self.accept_timeout)
            sess.listen = listen
            sess.data_port = listen.getsockname()[1]
            opened = self.agent.open(com, params, sess.data_port, pid)
            sess.handle = opened.get("handle") or ""
            sess.sock, _peer = listen.accept()
            sess.open_pty(sess.desired_baud)
            sess.state = "streaming"
            sess.clear_error()
            relay = threading.Thread(target=sess.relay, name="relay-%s" % pid, daemon=True)
            watch = threading.Thread(target=sess.watch_termios, args=(self._queue_baud,),
                                    name="baud-%s" % pid, daemon=True)
            sess.threads = [relay, watch]
            relay.start()
            watch.start()
            log("%s 已连接 %s -> %s" % (pid, com, sess.link))
        except AgentError as exc:
            self._cleanup_failed(sess)
            sess.fail(exc.code, exc.message)
        except (socket.timeout, socket.error) as exc:
            self._cleanup_failed(sess)
            sess.fail("DATA_CHANNEL_TIMEOUT", "数据通道未回连：%s" % exc)
        finally:
            if sess.listen is not None and sess.state != "streaming":
                self._cleanup_failed(sess)

    def _cleanup_failed(self, sess: PortSession) -> None:
        if sess.handle:
            try:
                self.agent.close(sess.handle)
            except AgentError:
                pass
        for attr in ("sock", "listen"):
            s = getattr(sess, attr)
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
                setattr(sess, attr, None)
        sess.handle = ""
        sess.data_port = 0

    def _recycle_channel(self, sess: PortSession) -> None:
        for attr in ("sock", "listen"):
            s = getattr(sess, attr)
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
                setattr(sess, attr, None)
        for attr in ("master_fd", "slave_fd"):
            fd = getattr(sess, attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(sess, attr, None)
        sess.pts = ""

    def _teardown(self, pid: str, state: str, code: str, reason: str = "") -> None:
        # 记到 Supervisor 上：sess 被 pop 后多数情况不再放回，挂在 sess 上会丢。
        self._recent_teardown = {
            "port": pid, "reason": reason or state or "idle",
            "at": now_iso(),
        }
        sess = self.sessions.pop(pid, None)
        if sess is None:
            return
        if sess.handle:
            try:
                self.agent.close(sess.handle)
            except AgentError as exc:
                log("%s 关 handle 失败：%s" % (pid, exc.code))
        sess.teardown()
        why = reason or state or "idle"
        log("%s 已拆除（%s）" % (pid, why))
        # 拆除原因同时落进会话对象，供 write_status 上报（2026-12-04）：
        # 只看 status.json 时，一次重建只能看到 rx 归零、pts 变号，看不出
        # 是 RX_STALLED / RELAY_DEAD / COM_CHANGED 哪一条干的，排查全靠翻日志。
        sess.last_teardown_reason = why
        sess.last_teardown_at = now_iso()
        if state in ("blocked", "absent", "busy", "error", "agent_down"):
            sess.state = state
            if code:
                sess.last_error_code = code
            self.sessions[pid] = sess  # 保留状态用于上报，下轮再决定

    # ---- 波特率联动 ----
    def _queue_baud(self, sess: PortSession, baud: int) -> None:
        if sess.handle:
            self._baud_queue.append((sess.id, sess.handle, baud))

    def drain_baud(self) -> None:
        while self._baud_queue:
            pid, handle, baud = self._baud_queue.pop(0)
            try:
                self.agent.baud(handle, baud)
                sess = self.sessions.get(pid)
                if sess is not None:
                    sess.desired_baud = baud
                log("%s 速率改为 %d" % (pid, baud))
            except AgentError as exc:
                log("%s 改速率失败：%s %s" % (pid, exc.code, exc.message))

    # ---- 状态文件 ----
    def status_payload(self) -> dict:
        ports = {}
        for pid, sess in self.sessions.items():
            spec = sess.spec
            physical = {
                "baudrate": _int_or(spec.get("baudrate"), 115200),
                "bytesize": _int_or(spec.get("bytesize"), 8),
                "parity": str(spec.get("parity") or "N").upper(),
                "stopbits": _int_or(spec.get("stopbits"), 1),
            }
            ports[pid] = {
                # 旧字段：工作台仍在读，只追加不删
                "id": pid,
                "label": spec.get("label") or pid,
                "windows_com": spec.get("windows_com") or "",
                "tcp_port": _int_or(spec.get("tcp_port"), 0),
                "control_port": _int_or(spec.get("control_port"), 0),
                "control_connected": sess.state == "streaming",
                "desired_baud": sess.desired_baud,
                "control_last_error": "",
                "link": sess.link,
                "pts": sess.pts,
                "listening": sess.listen is not None,
                "client_connected": sess.state == "streaming",
                "client_addr": "127.0.0.1" if sess.state == "streaming" else "",
                "connected_since": "",
                "rx_bytes": sess.rx_bytes,
                "tx_bytes": sess.tx_bytes,
                "dropped_bytes": sess.dropped_bytes,
                "last_error": sess.last_error,
                # 通道自检（2026-12-02）：距上次真收到字节过了多久（秒）。
                # 状态是 streaming 但这里一直涨，就是「说连着却没数据」——今天
                # 就是这样：rx 冻结在 2010，桥仍报正常，CCO 的帧全被吞。
                "rx_silent_s": (round(time.monotonic() - sess.last_rx_at, 1)
                                if sess.state == "streaming" and sess.last_rx_at else None),
                "rx_stalled": bool(
                    sess.state == "streaming" and sess.last_rx_at
                    and (time.monotonic() - sess.last_rx_at) > RX_STALL_SECONDS
                ),
                "physical": physical,
                # 新字段
                # 软链自检（2026-12-08）：状态是 streaming 但名字不在/指错时，
                # 上层拿到的信息必须能看出这一点——当天四个口一起「正常、打不开」，
                # 就是状态只报了连接、没报名字。
                "link_ok": self._link_ok(sess),
                "state": sess.state,
                "handle": sess.handle,
                "data_port": sess.data_port,
                "last_error_code": sess.last_error_code,
                "last_error_at": sess.last_error_at,
                "retry_at": (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(sess.retry_at))
                             if sess.retry_at else ""),
            }
        # 配置里有但还没会话的口也要出现在状态里（disabled 也要看得见）
        for spec in self._cfg.get("ports") or []:
            pid = spec["id"]
            if pid in ports:
                continue
            ports[pid] = {
                "id": pid, "label": spec.get("label") or pid,
                "windows_com": spec.get("windows_com") or "",
                "tcp_port": int(spec.get("tcp_port") or 0),
                "control_port": int(spec.get("control_port") or 0),
                "control_connected": False,
                "desired_baud": _int_or(spec.get("baudrate"), 115200),
                "control_last_error": "", "link": os.path.join(self._link_dir, pid),
                "pts": "", "listening": False, "client_connected": False, "client_addr": "",
                "connected_since": "", "rx_bytes": 0, "tx_bytes": 0, "dropped_bytes": 0,
                "last_error": "" if spec.get("enabled") else "配置已禁用",
                "physical": {
                    "baudrate": _int_or(spec.get("baudrate"), 115200),
                    "bytesize": _int_or(spec.get("bytesize"), 8),
                    "parity": str(spec.get("parity") or "N").upper(),
                    "stopbits": _int_or(spec.get("stopbits"), 1),
                },
                "state": "idle" if spec.get("enabled") else "idle",
                "handle": "", "data_port": 0, "last_error_code": "",
                "last_error_at": "", "retry_at": "",
            }
        return {
            "version": 1,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "updated_at": now_iso(),
            "config": os.path.abspath(self.config_path),
            "link_dir": self._link_dir,
            "listen_host": "127.0.0.1",
            "agent": {
                "state": self.agent_state,
                "base_url": self.agent.base,
                "contract_version": CONTRACT_VERSION,
                "last_error_code": "" if self.agent_state == "up" else "AGENT_DOWN",
                "last_error": self.agent_error,
                "last_ok_at": now_iso() if self.agent_state == "up" else "",
            },
            # 最近一次拆除的原因（2026-12-04）：排查「口总是自己重建」时，
            # 只看 ports 只能看到 rx 归零、pts 变号，看不出是哪条判定干的。
            "recent_teardown": getattr(self, "_recent_teardown", None),
            "ports": ports,
            # 配置新鲜度由桥自己如实报（2026-12-02）：先前恒写 False、也不报载入时刻，
            # 读状态的一方只能退回"进程启动时刻"做基准，改过一次配置就永久误报过期。
            # 现在报「这份配置载入的时刻」；载入时刻由文件 mtime 向上取整得来，
            # 未改动恒等于 mtime（不报过期），改动后 mtime 必然晚于它。
            "config_loaded_at": self._cfg_loaded_at,
            "config_mtime": file_mtime_iso(self.config_path),
            "config_stale": self._compute_stale(),
        }

    def _compute_stale(self) -> bool:
        """当前配置文件的 mtime 是否晚于本进程已载入的那一份。

        桥每秒 reconcile 前都会 load_config，所以这里通常为 False；只有配置刚被写入、
        还没轮到下一轮 reconcile 的那不到 1 秒窗口里才为 True——这是真话，不必粉饰。
        """
        loaded = self._cfg_loaded_at
        if not loaded or not self._cfg_mtime:
            return False
        current = file_mtime_iso(self.config_path)
        return bool(current) and current > loaded


    def write_status(self) -> None:
        try:
            atomic_write_json(self._status_path, self.status_payload())
        except OSError as exc:
            log("写状态文件失败：%s" % exc)

    # ---- 主循环 ----
    def cleanup_stale_links(self) -> None:
        """清掉本目录里**不属于任何启用口**的软链。

        原实现会把这个目录下所有软链一并删掉（2026-12-08 实测后果）：只要第二个
        supervisor 起来过一次，正在跑的那份的名字就全被清空，而它自己不会重建，
        于是四个口「状态正常、个个打不开」。现在只删和启用口无关的名字。
        """
        keep = set(self.enabled_ports())
        try:
            names = os.listdir(self._link_dir)
        except OSError:
            return
        for name in names:
            if name in keep:
                continue
            path = os.path.join(self._link_dir, name)
            if os.path.islink(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def run(self, interval: float = 1.0, max_seconds: float | None = None) -> int:
        self.load_config(force=True)
        self.cleanup_stale_links()
        deadline = None if max_seconds is None else self.clock() + max_seconds
        try:
            while not self._stopping:
                started = self.clock()
                try:
                    self.reconcile()
                    self.drain_baud()
                    self.write_status()
                except ValueError as exc:
                    log("配置非法，跳过本轮：%s" % exc)
                    self.write_status()
                except Exception as exc:  # noqa: BLE001 守护住，别让 supervisor 整个死掉
                    log("本轮异常：%r" % exc)
                if deadline is not None and self.clock() >= deadline:
                    break
                spent = self.clock() - started
                self._stopping = self._stopping or False
                time.sleep(max(0.0, interval - spent))
        finally:
            self.stop_all()
        return 0

    def stop_all(self) -> None:
        for pid in list(self.sessions):
            sess = self.sessions.pop(pid)
            if sess.handle:
                try:
                    self.agent.close(sess.handle)
                except AgentError:
                    pass
            sess.teardown()
        self.write_status()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def cmd_start(args) -> int:
    host = args.host or os.environ.get("SERIAL_AGENT_HOST") or _gateway_host()
    port = int(args.port or os.environ.get("SERIAL_AGENT_PORT") or 8766)
    token = _default_token()
    if not host:
        log("找不到宿主地址：用 --host 或 SERIAL_AGENT_HOST 指定")
        return 2
    agent = AgentClient(host, port, token)
    sup = Supervisor(args.config, agent)
    lock_fh = None
    if not args.once:
        # 单实例：8766 可能重复调 start，两个 supervisor 会互相抢口（2026-12-01 实际发生过）
        try:
            os.makedirs(os.path.dirname(LOCK_FILE) or "/run/hplc/serial", exist_ok=True)
            lock_fh = open(LOCK_FILE, "a+")
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("已有 supervisor 在跑（锁被持有），本次不启动")
            if lock_fh is not None:
                lock_fh.close()
            return 0
        try:
            with open(PID_FILE, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass

    def _stop(_signum, _frame):
        sup._stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log("supervisor 启动：agent=%s config=%s" % (agent.base, args.config))
    if args.once:
        sup.load_config(force=True)
        sup.reconcile()
        sup.write_status()
        sup.stop_all()
        return 0 if sup.agent_state == "up" else 1
    code = sup.run(interval=args.interval, max_seconds=args.max_seconds)
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    return code


def cmd_stop(_args) -> int:
    try:
        with open(PID_FILE, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        print("没有在跑的 supervisor")
        return 0
    if not _pid_alive(pid):
        print("残留 pid 文件（%s 已不在），已清理" % pid)
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not _pid_alive(pid):
            print("supervisor %s 已停止" % pid)
            return 0
        time.sleep(0.1)
    print("supervisor %s 未在 5s 内退出" % pid)
    return 1


def cmd_status(args) -> int:
    path = args.status_file
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        print("读不到状态文件：%s" % path)
        return 1
    agent = data.get("agent") or {}
    print("agent: %s (%s)  updated: %s" % (agent.get("state"), agent.get("base_url"),
                                           data.get("updated_at")))
    print("%-10s %-6s %-10s %-24s %s" % ("ID", "COM", "STATE", "PATH", "RX/TX"))
    for pid, p in sorted((data.get("ports") or {}).items()):
        print("%-10s %-6s %-10s %-24s %s/%s"
              % (pid, p.get("windows_com"), p.get("state"), p.get("link"),
                 p.get("rx_bytes"), p.get("tx_bytes")))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="WSL 串口 supervisor（动态接管）")
    sub = ap.add_subparsers(dest="cmd")
    p_start = sub.add_parser("start", help="前台运行 supervisor")
    p_start.add_argument("--config", default="config/serial_bridge.json")
    p_start.add_argument("--host", default="")
    p_start.add_argument("--port", default="")
    p_start.add_argument("--interval", type=float, default=1.0)
    p_start.add_argument("--once", action="store_true", help="跑一轮就退出（调试用）")
    p_start.add_argument("--max-seconds", type=float, default=None)
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="停掉在跑的 supervisor")
    p_stop.set_defaults(func=cmd_stop)

    p_status = sub.add_parser("status", help="打印状态文件摘要")
    p_status.add_argument("--status-file", default=DEFAULT_STATUS)
    p_status.set_defaults(func=cmd_status)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
