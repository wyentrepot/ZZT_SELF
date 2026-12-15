# -*- coding: utf-8 -*-
"""serial_ctl.py 的用例：mock 8766 串口代理，不需要 Windows、不碰真实串口。

覆盖契约里的主路径：开一个口（PTY + 软链 + 字节直通）、blocked 不重试、
absent 退避、配置禁用即拆、agent 不可达降级、状态文件字段齐全。
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("serial_ctl", HERE.parent / "scripts" / "serial_ctl.py")
ctl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ctl)


class FakeAgent:
    """最小的 8766 代理：端口表可改，open 时反向连 data_port。"""

    def __init__(self):
        self.blocked: set[str] = set()
        self.opens: list[dict] = []
        self.closed: list[str] = []
        self.bauds: list[tuple[str, int]] = []
        self.open_error: dict | None = None
        self.no_connect = False
        self.conn = None
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self._server.server_address[1]
        self.thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        agent = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # 静音
                pass

            def _send(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _ok(self, data):
                data.setdefault("contract_version", 1)
                self._send(200, {"ok": True, "data": data})

            def _err(self, code, http):
                self._send(http, {"ok": False, "error": {"code": code, "message": code}})

            def do_GET(self):  # noqa: N802
                if self.path == "/api/v1/agent/ports":
                    ports = [{"com": "COM12", "present": True, "device": "fake",
                              "blocked": "COM12" in agent.blocked,
                              "owner": None, "port_id": None},
                             {"com": "COM18", "present": True, "device": "fake",
                              "blocked": "COM18" in agent.blocked,
                              "owner": None, "port_id": None}]
                    return self._ok({"ports": ports, "blocked": sorted(agent.blocked)})
                if self.path == "/api/v1/agent/handles":
                    return self._ok({"handles": []})
                return self._err("HANDLE_INVALID", 404)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/v1/agent/open":
                    if agent.open_error:
                        return self._err(agent.open_error["code"], agent.open_error["http"])
                    if body["com"] in agent.blocked:
                        return self._err("COM_BLOCKED", 409)
                    agent.opens.append(body)
                    handle = "h-%d" % (len(agent.opens))
                    if not agent.no_connect:
                        # 反向连数据口，模拟 Windows 端泵
                        conn = socket.create_connection(("127.0.0.1", body["data_port"]), timeout=3)
                        agent.conn = conn
                    return self._ok({"handle": handle, "com": body["com"],
                                     "data_port": body["data_port"], "data_host": "127.0.0.1"})
                if self.path.endswith("/close"):
                    handle = self.path.split("/")[-2]
                    agent.closed.append(handle)
                    return self._ok({"handle": handle, "closed": True})
                if self.path.endswith("/baud"):
                    handle = self.path.split("/")[-2]
                    agent.bauds.append((handle, body.get("baudrate")))
                    return self._ok({"handle": handle, "baudrate": body.get("baudrate")})
                return self._err("BAD_PARAMS", 400)

        return H

    def stop(self):
        if self.conn:
            try:
                self.conn.close()
            except OSError:
                pass
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture()
def env(tmp_path):
    link_dir = tmp_path / "serial"
    link_dir.mkdir()
    status = tmp_path / "status.json"
    agent = FakeAgent()
    cfg = {
        "version": 1,
        "wsl": {"link_dir": str(link_dir), "status_file": str(status)},
        "ports": [
            {"id": "cco-main", "label": "CCO", "windows_com": "COM12", "tcp_port": 8819,
             "baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1, "enabled": True},
            {"id": "sta-main", "label": "STA", "windows_com": "COM18", "tcp_port": 8818,
             "baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1, "enabled": False},
        ],
    }
    cfg_path = tmp_path / "serial_bridge.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sup = ctl.Supervisor(str(cfg_path), ctl.AgentClient("127.0.0.1", agent.port, "t"),
                         status_path=str(status), link_dir=str(link_dir))
    yield sup, agent, cfg_path, link_dir, status
    sup.stop_all()
    agent.stop()


def test_open_creates_link_and_passes_bytes(env):
    sup, agent, _cfg, link_dir, status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "streaming"
    link = link_dir / "cco-main"
    assert link.is_symlink()
    assert os.path.realpath(link).startswith("/dev/pts/")

    # Windows 端发来的字节要出现在 PTY 上
    agent.conn.sendall(b"beacon-from-cco\r\n")
    fd = os.open(str(link), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        buf = b""
        for _ in range(50):
            try:
                buf += os.read(fd, 4096)
            except BlockingIOError:
                pass
            if b"beacon-from-cco" in buf:
                break
            time.sleep(0.02)
    finally:
        os.close(fd)
    assert b"beacon-from-cco" in buf, buf

    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    port = data["ports"]["cco-main"]
    assert port["state"] == "streaming"
    assert port["client_connected"] is True
    assert port["last_error_code"] == ""
    assert data["agent"]["state"] == "up"
    # 旧字段仍在（工作台读）
    for field in ("tcp_port", "control_port", "listening", "rx_bytes", "tx_bytes", "pts"):
        assert field in port
    assert port["rx_bytes"] >= len(b"beacon-from-cco\r\n")


def test_blocked_tears_down_and_does_not_retry(env):
    sup, agent, _cfg, link_dir, _status = env
    sup.reconcile()
    assert sup.sessions["cco-main"].state == "streaming"
    agent.blocked.add("COM12")
    sup.reconcile()
    assert not (link_dir / "cco-main").is_symlink()
    sess = sup.sessions["cco-main"]
    assert sess.state == "blocked"
    assert sess.retry_at == 0.0  # blocked 不重试
    before = len(agent.opens)
    sup.reconcile()
    sup.reconcile()
    sup.reconcile()
    assert len(agent.opens) == before
    assert sup.sessions["cco-main"].state == "blocked"

    # 解禁后必须自动恢复（盲测 2026-12-15：原来 blocked 卡死，只能重启）
    agent.blocked.clear()
    sup.reconcile()
    assert sup.sessions["cco-main"].state == "streaming"
    assert len(agent.opens) == before + 1


def test_open_bad_params_marks_error_then_recovers(env, tmp_path):
    """配置参数非法：如实报 error，不许永远卡在 opening；修好自动恢复。"""
    sup, _agent, cfg_path, _link_dir, _status = env
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["ports"][0]["bytesize"] = "x"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 1, time.time() + 1))
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "error"
    assert sess.last_error_code == "BAD_PARAMS"
    cfg["ports"][0]["bytesize"] = 8
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 1, time.time() + 1))
    sup.reconcile()
    assert sup.sessions["cco-main"].state == "streaming"


def test_absent_backs_off(env):
    sup, agent, _cfg, _link_dir, _status = env
    agent.open_error = {"code": "COM_ABSENT", "http": 404}
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "absent"
    assert sess.last_error_code == "COM_ABSENT"
    assert sess.retry_at > 0


def test_disable_in_config_tears_down(env):
    sup, _agent, cfg_path, link_dir, _status = env
    sup.reconcile()
    assert (link_dir / "cco-main").is_symlink()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["ports"][0]["enabled"] = False
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 1, time.time() + 1))
    sup.reconcile()
    assert "cco-main" not in sup.sessions
    assert not (link_dir / "cco-main").is_symlink()


def test_agent_down_degrades(env):
    sup, agent, _cfg, link_dir, status = env
    sup.reconcile()
    agent.stop()
    sup.reconcile()
    assert sup.agent_state == "down"
    # 2026-12-15 起对端数据连接关闭 relay 如实退出（EOF 不再空转装活）：
    # 代理一死通道就是死的，会话按 RELAY_DEAD 拆掉，等代理回来重开——
    # 不再出现「agent_down 状态挂在已死的通道上」。
    deadline = time.time() + 2.0
    while "cco-main" in sup.sessions and time.time() < deadline:
        time.sleep(0.05)
        sup.reconcile()
    assert "cco-main" not in sup.sessions
    assert (link_dir / "cco-main").is_symlink() is False
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    assert data["agent"]["state"] == "down"
    assert data["agent"]["last_error_code"] == "AGENT_DOWN"


def test_data_timeout_closes_handle(env):
    """agent 说打开成功却不回连：必须关 handle、记 DATA_CHANNEL_TIMEOUT。"""
    sup, agent, _cfg, _link_dir, _status = env
    agent.no_connect = True
    sup.accept_timeout = 0.3
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "error"
    assert sess.last_error_code == "DATA_CHANNEL_TIMEOUT"
    assert agent.closed == ["h-1"]
    assert sess.retry_at > 0


def test_start_is_single_instance(tmp_path, monkeypatch):
    """第二次 start 必须直接退出，不能起第二个 supervisor 抢口。"""
    cfg = tmp_path / "serial_bridge.json"
    cfg.write_text(json.dumps({"version": 1, "ports": []}), encoding="utf-8")
    lock = tmp_path / "ctl.lock"

    import fcntl
    monkeypatch.setattr(ctl, "LOCK_FILE", str(lock))
    monkeypatch.setattr(ctl, "PID_FILE", str(tmp_path / "ctl.pid"))
    monkeypatch.setenv("SERIAL_AGENT_HOST", "127.0.0.1")

    holder = open(str(lock), "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        rc = ctl.main(["start", "--config", str(cfg)])
        assert rc == 0                       # 不报错，只是不动手
        assert not (tmp_path / "ctl.pid").exists()
    finally:
        holder.close()


def test_status_reports_config_loaded_at_not_stale(env):
    """状态必须自报「配置载入时刻」且默认不判过期（2026-12-02 修）。

    背景：桥每秒热加载配置，但旧状态文件恒写 ``config_stale=False`` 且不报载入
    时刻，工作台读不到基准只能退回进程启动时刻，于是"进程起来后改过配置"被永久
    误报成"还在用旧配置、需重启两侧桥"。这里钉住自报载入时刻与未改判据。
    """
    sup, _agent, cfg_path, _link_dir, status = env
    sup.reconcile()
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))

    assert data.get("config_loaded_at"), data
    assert data.get("config_mtime"), data
    # 刚载入完，文件没再动过 → 必须是「未过期」，不能误报
    assert data["config_stale"] is False
    # 载入时刻不得早于文件 mtime（向上取整保证），否则读方会把同一秒的改动当过期
    assert data["config_loaded_at"] >= data["config_mtime"]
    # started_at 仍然保留（进程启动时刻是另一回事，别混作载入时刻）
    assert data.get("started_at")
    assert data["started_at"] <= data["config_loaded_at"]


def test_status_marks_stale_when_file_changed_after_load(env, tmp_path):
    """配置在载入后被改、且还没轮到下一轮 reconcile → 如实报过期。"""
    sup, _agent, cfg_path, _link_dir, status = env
    sup.reconcile()
    # 把配置文件改成更晚的 mtime（+5s），模拟"刚写完、还没到下一轮 reconcile"
    future = time.time() + 5
    os.utime(str(cfg_path), (future, future))
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    assert data["config_stale"] is True, data

    # 下一轮 load_config 之后，新配置生效，过期标记必须消失
    sup.reconcile()
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    assert data["config_stale"] is False, data
    assert data["config_loaded_at"] >= data["config_mtime"]


def test_com_change_reopens_on_new_port(env):
    """配置里换了 Windows COM，正在 streaming 的口必须真拆真开（2026-12-02 修）。

    原行为：reconcile 对 streaming 会话无条件 `continue`，新 spec 只存进
    sess.spec，而 spec 只在下次 _open 时读——streaming 的口永远轮不到，
    于是"配置改了口、桥还抱着旧 COM"，状态里却显示新 COM，极具欺骗性。
    """
    sup, agent, cfg_path, link_dir, status = env
    sup.reconcile()
    assert sup.sessions["cco-main"].state == "streaming"
    first_handle = sup.sessions["cco-main"].handle

    # 把 cco-main 换到另一个 COM
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["ports"][0]["windows_com"] = "COM99"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 1, time.time() + 1))
    sup.reconcile()

    sess = sup.sessions["cco-main"]
    assert sess.state == "streaming"
    # 真在新口上重开：旧 handle 已关，新 open 落在 COM99
    assert first_handle in agent.closed
    assert any(item.get("com") == "COM99" for item in agent.opens), agent.opens
    assert sess.spec["windows_com"] == "COM99"
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    assert data["ports"]["cco-main"]["windows_com"] == "COM99"
    assert data["ports"]["cco-main"]["state"] == "streaming"


def test_baud_only_change_does_not_tear_down(env):
    """只改波特率不拆会话：波特率有独立热切换链路，不该被当换口处理。"""
    sup, agent, cfg_path, _link_dir, _status = env
    sup.reconcile()
    handle = sup.sessions["cco-main"].handle
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["ports"][0]["baudrate"] = 9600
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 1, time.time() + 1))
    sup.reconcile()
    assert sup.sessions["cco-main"].handle == handle      # 还是同一个会话
    assert handle not in agent.closed
    # 但新 spec 要带过去，供后续 baud 联动使用
    assert sup.sessions["cco-main"].spec["baudrate"] == 9600


def test_stalled_channel_is_rebuilt(env, monkeypatch):
    """streaming 但长时间零字节 → 桥主动拆了重建（2026-12-02 通道自检）。

    现场：COM4 的会话句柄假活，rx 冻结在 2010 不动，桥却报 streaming，
    CCO 的帧全被吞掉，排查一路往协议/接线/固件上跑。
    """
    sup, agent, _cfg, link_dir, status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "streaming"
    first_handle = sess.handle

    # 把「上次收到字节」拨到很久以前，模拟通道假活
    monkeypatch.setattr(ctl, "RX_STALL_SECONDS", 60.0)
    sess.last_rx_at = time.monotonic() - 120.0
    assert sup._rx_stalled(sess) is True

    sup.reconcile()
    # 旧会话已拆、旧 handle 已关，并且重新开了一个新会话
    assert first_handle in agent.closed
    assert sup.sessions["cco-main"].state == "streaming"
    assert sup.sessions["cco-main"].handle not in (first_handle, "")


def test_fresh_channel_not_stalled(env):
    """刚收到字节的口不能判假活，否则会把正常口反复拆了重建。"""
    sup, _agent, _cfg, _link_dir, _status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    sess.last_rx_at = time.monotonic()
    assert sup._rx_stalled(sess) is False


def test_status_reports_rx_silence(env):
    """状态里要如实给出「距上次收字节多久」和是否假活，别只报 streaming。"""
    sup, _agent, _cfg, _link_dir, status = env
    sup.reconcile()
    sup.sessions["cco-main"].last_rx_at = time.monotonic()
    sup.write_status()
    data = json.loads(status.read_text(encoding="utf-8"))
    port = data["ports"]["cco-main"]
    assert port["rx_silent_s"] is not None and port["rx_silent_s"] >= 0
    assert port["rx_stalled"] is False


def test_dead_relay_thread_is_rebuilt(env):
    """转发线程已死、state 还报 streaming → 桥必须拆了重建（2026-12-04）。

    现场：simcon（COM4/9600E）反复 open/close 后，上层写进来报
    `write failed: [Errno 5] Input/output error`，而桥自检仍显示
    state=streaming、last_error 为空；只有 disable→enable 换一对 PTY 才恢复。

    根因：relay 里一次 os.write 失败就 break 退出整个线程并置 stop，
    **sess.state 仍是 streaming**，而全代码没有任何地方检查 relay 是否还活着。
    于是数据没人往 PTY 转发，上层看到的就是 EIO。
    """
    sup, agent, _cfg, _link_dir, _status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "streaming"
    first_handle = sess.handle

    # 模拟 relay 线程已退出（真实场景：写 PTY 失败后 break）
    class DeadThread:
        name = "relay-cco-main"

        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    sess.threads = [DeadThread()]
    assert sup._relay_dead(sess) is True

    sup.reconcile()
    assert first_handle in agent.closed, "死掉的会话必须拆，旧 handle 要关"
    assert sup.sessions["cco-main"].state == "streaming"
    assert sup.sessions["cco-main"].handle not in (first_handle, "")


def test_live_relay_thread_not_rebuilt(env):
    """relay 还活着就不能拆，否则会把正常口反复重建。"""
    sup, _agent, _cfg, _link_dir, _status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sup._relay_dead(sess) is False


def test_relay_dead_needs_streaming_state(env):
    """非 streaming 的会话不参与这条判定（交给原有状态机处理）。"""
    sup, _agent, _cfg, _link_dir, _status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    sess.state = "opening"

    class DeadThread:
        name = "relay-cco-main"

        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    sess.threads = [DeadThread()]
    assert sup._relay_dead(sess) is False


def test_reopen_resets_stop_event(env):
    """复用同一个会话对象重开时，必须清掉上一轮的 stop（2026-12-04）。

    踩到的现场：端口重建用的是同一个 PortSession，上一轮 relay 退出时置了
    stop；不清就重开，新 relay 一进循环就看见 stop 已置、立刻退出，
    _relay_dead 随即判死 → 每秒拆建一次，pts 号反复变、rx 反复归零。
    """
    sup, _agent, _cfg, _link_dir, _status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.stop.is_set() is False

    # 模拟上一轮退出：stop 被置位，但对象被留着复用
    sess.stop.set()
    sup._open("cco-main", sess.spec)

    assert sess.stop.is_set() is False, "重开必须重置 stop，否则新 relay 一起就死"


def test_relay_exits_on_peer_eof():
    """对端关数据连接 → relay 必须退出并留原因（2026-12-15 修 EOF 空转）。

    原实现把 recv 的 b"" 当「没数据」继续转圈：线程不退出（_relay_dead
    看不见）、口假活、白烧 CPU。
    """
    import pty as pty_mod

    sess = ctl.PortSession({"id": "eof-test", "windows_com": "COM12", "baudrate": 115200},
                           link_dir="/tmp/serial-ctl-eof-test")
    master_fd, slave_fd = pty_mod.openpty()
    agent_side, peer = socket.socketpair()
    sess.sock = agent_side
    sess.master_fd = master_fd
    sess.slave_fd = slave_fd  # 由会话持有，防止 GC 关掉导致 master 读 EIO
    sess.pts = os.ttyname(slave_fd)
    th = threading.Thread(target=sess.relay, daemon=True)
    th.start()
    time.sleep(0.1)
    peer.close()  # 对端（Windows 代理）关闭数据连接
    deadline = time.time() + 3.0
    while th.is_alive() and time.time() < deadline:
        time.sleep(0.02)
    assert not th.is_alive(), "EOF 后 relay 必须退出，不许空转"
    assert "EOF" in sess.last_error


def test_recreates_link_deleted_while_streaming(env):
    """软链被外部删掉后必须自己补回（2026-12-08 实测：删了不补，状态照样报正常）。"""

    sup, _agent, _cfg, link_dir, status = env
    sup.reconcile()
    sess = sup.sessions["cco-main"]
    assert sess.state == "streaming"
    link = link_dir / "cco-main"
    os.unlink(link)
    assert not link.exists()

    sup.reconcile()

    assert link.is_symlink(), "streaming 的口丢了软链，reconcile 必须补回"
    assert os.readlink(link) == sess.pts
    # 会话本身不能被拆（补名字不该影响正在跑的收发）
    assert sup.sessions["cco-main"] is sess
    assert sess.state == "streaming"


def test_status_reports_link_missing(env):
    """状态不能只报连接：名字不在时必须能看出来。"""

    sup, _agent, _cfg, link_dir, status = env
    sup.reconcile()
    os.unlink(link_dir / "cco-main")
    sup.write_status()
    port = json.loads(status.read_text(encoding="utf-8"))["ports"]["cco-main"]
    assert port["state"] == "streaming"
    assert port["link_ok"] is False


def test_cleanup_keeps_enabled_port_links(env):
    """清理不能把启用口的名字一并删掉（原实现会清空整个目录）。"""

    sup, _agent, _cfg, link_dir, _status = env
    sup.reconcile()
    assert (link_dir / "cco-main").is_symlink()
    other = link_dir / "stale-one"
    os.symlink("/dev/pts/999", other)

    sup.cleanup_stale_links()

    assert (link_dir / "cco-main").is_symlink(), "启用口的名字不能被清掉"
    assert not other.exists(), "无关的名字要清掉"
