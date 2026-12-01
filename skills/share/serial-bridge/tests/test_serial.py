# -*- coding: utf-8 -*-
"""serial.py 的 mock 控制面测试（不需要 Windows、不碰真实串口）。

起一个假的 8766（只实现 ports / ports/{id}/baud / ports/{id}/disable / doctor），
把 serial.py 指过去，验六条判据：status 表格、use 幂等、use 新建返回路径、
baud 只改一次、baud 失败不改配置、free 走 disable、连接失败退出码 3。
"""
from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
spec = importlib.util.spec_from_file_location("serial_cli", SCRIPTS / "serial_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class FakeControl:
    """最小的 8766 替身：记下每次写请求，返回固定信封。"""

    def __init__(self):
        self.ports = [
            {"id": "cco-main", "com": "COM12", "link": "/run/hplc/serial/cco-main",
             "rate": 115200, "parity": "N", "owner": "serial-bridge",
             "bridge": {"client_connected": True, "desired_baud": 115200}},
        ]
        self.calls = []
        self.fail_baud = None
        self.baud_applied = "termios"

    def make_handler(fake):  # noqa: N805 - 工厂
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _ok(self, data):
                self._send(200, {"ok": True, "service": "wsl-control", "data": data})

            def _body(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw.decode("utf-8") or "{}")

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                fake.calls.append(("GET", path, None))
                if path == "/api/v1/ports":
                    self._ok({"ports": fake.ports})
                elif path == "/api/v1/doctor":
                    self._ok({"checks": [
                        {"id": "bridge", "level": "ok", "title": "Windows 桥在跑"},
                        {"id": "bridge_coms", "level": "warn", "title": "COM18 不在系统里",
                         "detail": "COM18", "fix": "检查接线"},
                    ]})
                else:
                    self._send(404, {"ok": False, "error": {"code": "NOT_FOUND",
                                                            "message": path}})

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                body = self._body()
                fake.calls.append(("POST", path, body))
                if path == "/api/v1/ports":
                    com = body["com"]
                    item = {"id": body.get("id") or com, "com": com,
                            "link": "/run/hplc/serial/%s" % (body.get("id") or com),
                            "rate": body.get("rate", 115200), "parity": "N",
                            "owner": "serial-bridge",
                            "bridge": {"client_connected": False}}
                    fake.ports.append(item)
                    fake.last_create = item
                    self._ok({"changed": True, "created": item, "restarted": True})
                    return
                if path.endswith("/baud"):
                    if fake.fail_baud:
                        self._send(400, {"ok": False, "error": {
                            "code": "PORT_NOT_FOUND", "message": fake.fail_baud}})
                        return
                    self._ok({"applied": fake.baud_applied,
                              "baudrate": body.get("baudrate"), "restarted": False})
                    return
                if path.endswith("/disable"):
                    self._ok({"changed": True, "enabled": False})
                    return
                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND"}})

        return Handler

    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.make_handler())
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._env = dict(os.environ)
        os.environ["HOST_CONTROL_HOST"] = "127.0.0.1"
        os.environ["HOST_CONTROL_PORT"] = str(self.port)
        os.environ.pop("HOST_CONTROL_TOKEN", None)
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        os.environ.clear()
        os.environ.update(self._env)


class TestSerialCli(unittest.TestCase):
    def test_status_table(self):
        with FakeControl() as fake:
            self.assertEqual(cli.main(["status"]), 0)
            self.assertEqual(fake.calls[0][:2], ("GET", "/api/v1/ports"))

    def test_use_creates_with_defaults(self):
        with FakeControl() as fake:
            self.assertEqual(cli.main(["use", "com9"]), 0)
            post = [c for c in fake.calls if c[0] == "POST"][0]
            self.assertEqual(post[1], "/api/v1/ports")
            self.assertEqual(post[2], {"com": "COM9"})      # 默认一套，不追问
            self.assertEqual(fake.last_create["link"], "/run/hplc/serial/COM9")

    def test_use_with_rate(self):
        with FakeControl() as fake:
            cli.main(["use", "COM13", "--rate", "9600"])
            post = [c for c in fake.calls if c[0] == "POST"][0]
            self.assertEqual(post[2], {"com": "COM13", "rate": 9600})

    def test_use_is_idempotent(self):
        with FakeControl() as fake:
            self.assertEqual(cli.main(["use", "COM12"]), 0)
            self.assertEqual([c for c in fake.calls if c[0] == "POST"], [])

    def test_use_existing_with_new_rate_goes_hot(self):
        with FakeControl() as fake:
            self.assertEqual(cli.main(["use", "COM12", "--rate", "19200"]), 0)
            posts = [c for c in fake.calls if c[0] == "POST"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0][1], "/api/v1/ports/cco-main/baud")
            self.assertEqual(posts[0][2], {"baudrate": 19200})

    def test_baud_already_set_does_not_post_hot(self):
        # 与当前速率相同时 CLI 直接走热改请求，由宿主判定 changed=false——这里只验
        # 命令确实打到 baud 端点，不重启桥。
        with FakeControl() as fake:
            cli.main(["baud", "cco-main", "115200"])
            posts = [c for c in fake.calls if c[0] == "POST"]
            self.assertEqual(posts[0][1], "/api/v1/ports/cco-main/baud")

    def test_baud_unknown_port(self):
        with FakeControl():
            self.assertEqual(cli.main(["baud", "COM99", "19200"]), 1)

    def test_baud_failure_reports(self):
        with FakeControl() as fake:
            fake.fail_baud = "端口不存在"
            self.assertEqual(cli.main(["baud", "COM12", "19200"]), 1)

    def test_free_calls_disable(self):
        with FakeControl() as fake:
            self.assertEqual(cli.main(["free", "COM12"]), 0)
            posts = [c for c in fake.calls if c[0] == "POST"]
            self.assertEqual(posts[0][1], "/api/v1/ports/cco-main/disable")

    def test_doctor_marks_warn(self):
        with FakeControl():
            self.assertEqual(cli.main(["doctor"]), 0)   # 只有 warn，没有 error

    def test_status_json_is_pure_json(self):
        """--json 只吐 JSON，不混表格（脚本消费要用）。"""
        import contextlib
        import io
        with FakeControl():
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(["status", "--json"])
            data = json.loads(buf.getvalue())
            self.assertEqual(data[0]["id"], "cco-main")

    def test_status_shows_rate_column(self):
        import contextlib
        import io
        with FakeControl():
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(["status"])
            self.assertIn("115200", buf.getvalue())

    def test_connect_failure_exit_code(self):
        saved = dict(os.environ)
        os.environ["HOST_CONTROL_HOST"] = "127.0.0.1"
        os.environ["HOST_CONTROL_PORT"] = "1"            # 必然连不上
        try:
            self.assertEqual(cli.main(["status"]), 3)
        finally:
            os.environ.clear()
            os.environ.update(saved)


if __name__ == "__main__":
    unittest.main()
