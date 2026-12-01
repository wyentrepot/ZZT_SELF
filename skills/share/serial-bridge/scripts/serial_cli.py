#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""serial.py — 把 Windows 的 COM 变成 WSL 里一条可打开的 PTY 路径。

只管接管这一段：接管（use）、改速率（baud）、交还（free）、看现状（status）、
自检（doctor）。拿到 /run/hplc/serial/<id> 之后怎么用是调用方的事。

    serial status
    serial use COM9 [--rate 115200] [--id <名字>]
    serial baud COM9 19200
    serial free COM9

环境变量：
    HOST_CONTROL_PORT   8766 端口，默认 8766
    HOST_CONTROL_HOST   显式指定宿主地址；默认取默认路由网关
    HOST_CONTROL_TOKEN  令牌；缺省读 %USERPROFILE%\\.wsl-control\\token

退出码：0 成功；1 判定不过/操作失败；2 用法错误；3 连不上控制面。
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_PORT = 8766
TOKEN_HINTS = (
    r"%USERPROFILE%\.wsl-control\token",
    r"C:\Users\Public\.wsl-control\token",
)


# ---------------------------------------------------------------- 接入 8766

def _gateway_host() -> str:
    """WSL 访问宿主：默认路由的网关，回环时说明没开 NAT 直连。"""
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


def _host() -> str:
    return os.environ.get("HOST_CONTROL_HOST") or _gateway_host()


def _port() -> int:
    try:
        return int(os.environ.get("HOST_CONTROL_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


def _token() -> str:
    token = os.environ.get("HOST_CONTROL_TOKEN")
    if token:
        return token.strip()
    # WSL 侧常见路径：/mnt/c/Users/<user>/.wsl-control/token
    candidates = ["/mnt/c/Users/Public/.wsl-control/token"]
    users = "/mnt/c/Users"
    try:
        for name in os.listdir(users):
            if name in ("Public", "Default", "All Users", "desktop.ini"):
                continue
            candidates.insert(0, "%s/%s/.wsl-control/token" % (users, name))
    except OSError:
        pass
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            continue
    return ""


def _is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    host = _host()
    if not host:
        raise SystemExit("找不到宿主地址（默认路由没有网关）。设 HOST_CONTROL_HOST 后重试。")
    url = "http://%s:%d%s" % (host, _port(), path)
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if not _is_loopback(host):
        token = _token()
        if token:
            headers["X-Host-Token"] = token
        else:
            raise SystemExit(
                "缺宿主令牌：找 %s 里的 token，或设 HOST_CONTROL_TOKEN。"
                % " 或 ".join(TOKEN_HINTS))
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw or "{}")
        except ValueError:
            return exc.code, {"error": {"code": "HTTP_%d" % exc.code, "message": raw}}
    except urllib.error.URLError as exc:
        raise SystemExit("连不上宿主控制面 http://%s:%d（%s）。宿主 wsl-control 起了吗？"
                         % (host, _port(), exc.reason)) from None


def _data(payload: dict) -> dict:
    return payload.get("data") if isinstance(payload.get("data"), dict) else {}


def _fail(payload: dict, code: int) -> int:
    err = payload.get("error") or {}
    message = err.get("message") or payload.get("message") or "请求失败"
    detail = err.get("detail")
    print("❌ %s%s" % (err.get("code") or ("HTTP_%d" % code),
                      ("：" + message) if message else ""))
    if detail:
        print("   %s" % json.dumps(detail, ensure_ascii=False))
    return 1


# ---------------------------------------------------------------- 五个命令

def _ports() -> list[dict]:
    code, payload = _request("GET", "/api/v1/ports")
    if code != 200 or not payload.get("ok"):
        return []
    return _data(payload).get("ports") or []


def _find(ref: str) -> dict | None:
    ref = (ref or "").strip()
    upper = ref.upper()
    ports = _ports()
    for item in ports:
        if item.get("id") == ref:
            return item
    for item in ports:
        if str(item.get("com") or "").upper() == upper:
            return item
    return None


def cmd_status(args) -> int:
    ports = _ports()
    if args.json:
        print(json.dumps(ports, ensure_ascii=False, indent=2))
        return 0
    if not ports:
        print("（宿主没有已接管的串口）")
        return 0
    rows = [("ID", "COM", "PATH", "RATE", "FRAME", "OWNER", "CH")]
    for item in ports:
        bridge = item.get("bridge") or {}
        frame = "8%s1" % (item.get("parity") or "N")
        rows.append((
            str(item.get("id") or ""),
            str(item.get("com") or ""),
            str(item.get("link") or ""),
            str(item.get("rate") if item.get("rate") is not None else (bridge.get("desired_baud") or "")),
            frame,
            str(item.get("owner") or ""),
            "ok" if bridge.get("client_connected") else "-",
        ))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for index, row in enumerate(rows):
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
        if index == 0:
            print("  ".join("-" * w for w in widths))
    print("\n* PTY 侧恒为 N；真实校验位在 Windows 侧 config/serial_bridge.json。")
    return 0


def cmd_use(args) -> int:
    com = (args.com or "").strip().upper()
    if not com.startswith("COM"):
        print("❌ 用法：serial use COM9 [--rate 115200]")
        return 2
    existing = _find(com)
    if existing and existing.get("owner") == "disabled":
        # 交还过的口：配置条目还在（enabled=false），重新启用而不是新建
        return _reenable(existing, args)
    if existing:
        # 幂等：已接管就只报路径；--rate 不同就走热改
        link = existing.get("link")
        rate = existing.get("baud")
        if args.rate and int(args.rate) != int(rate or 0):
            return _set_baud(str(existing.get("id")), args.rate, link)
        print("✅ %s 已在手：%s（%s 8%s1，owner=%s）" % (
            com, link, rate, existing.get("parity") or "N", existing.get("owner")))
        return 0
    body = {"com": com}
    if args.rate:
        body["rate"] = int(args.rate)
    if args.id:
        body["id"] = args.id
    code, payload = _request("POST", "/api/v1/ports", body)
    if code != 200 or not payload.get("ok"):
        return _fail(payload, code)
    data = _data(payload)
    created = data.get("created") or {}
    port_id = created.get("id") or com
    link = "/run/hplc/serial/%s" % port_id
    print("✅ 已接管 %s → %s" % (com, link))
    print("   %s 8%s1%s" % (created.get("baudrate"), created.get("parity") or "N",
                            "（桥已重启，其他口断连 5~15s）" if data.get("restarted") else ""))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _reenable(port: dict, args) -> int:
    """把交还过的口重新启用（只重启一次桥）。"""
    port_id = str(port.get("id") or "")
    code, payload = _request("POST", "/api/v1/ports/%s/enable" % port_id, {})
    if code != 200 or not payload.get("ok"):
        return _fail(payload, code)
    link = port.get("link") or ("/run/hplc/serial/%s" % port_id)
    print("✅ 重新接管 %s → %s" % (port.get("com"), link))
    if args.rate and int(args.rate) != int(port.get("rate") or 0):
        return _set_baud(port_id, args.rate, link)
    return 0


def _set_baud(port_id: str, rate: int, link: str | None) -> int:
    code, payload = _request("POST", "/api/v1/ports/%s/baud" % port_id, {"baudrate": int(rate)})
    if code != 200 or not payload.get("ok"):
        return _fail(payload, code)
    data = _data(payload)
    applied = data.get("applied")
    fallback = data.get("fallback") or {}
    if applied == "none" and fallback.get("applied") == "control":
        applied = "control"
    where = link or data.get("link") or ("/run/hplc/serial/%s" % port_id)
    if applied in ("termios", "control"):
        print("✅ %s → %s baud（%s，未重启桥）" % (
            where, data.get("baudrate"), "termios" if applied == "termios" else "控制口"))
        return 0
    print("❌ 改波特率没生效：%s" % (data.get("detail") or "见宿主日志"))
    print("   口没被打开时 termios 走不通，控制口也没接上；确认桥在跑：serial status")
    return 1


def cmd_baud(args) -> int:
    port = _find(args.port)
    if not port:
        print("❌ 没接管过 %s；先 serial use %s" % (args.port, args.port))
        return 1
    return _set_baud(str(port.get("id")), args.rate, port.get("link"))


def cmd_free(args) -> int:
    port = _find(args.port)
    if not port:
        print("❌ 没接管过 %s" % args.port)
        return 1
    code, payload = _request("POST", "/api/v1/ports/%s/disable" % port.get("id"), {})
    if code != 200 or not payload.get("ok"):
        return _fail(payload, code)
    print("✅ 已交还 %s（COM 归 Windows 工具，路径随桥重启消失）" % port.get("com"))
    return 0


def cmd_doctor(args) -> int:
    code, payload = _request("GET", "/api/v1/doctor")
    if code == 200 and payload.get("ok"):
        data = _data(payload)
        checks = data.get("checks") or []
        bad = [c for c in checks if c.get("level") in ("error", "warn")]
        for item in checks:
            mark = {"ok": "✓", "warn": "!", "error": "✗", "info": "·"}.get(
                item.get("level"), "·")
            print("%s %-16s %s" % (mark, item.get("id") or "", item.get("title") or ""))
            if item.get("detail") and item.get("level") in ("error", "warn"):
                print("    %s" % item.get("detail"))
            if item.get("fix") and item.get("level") in ("error", "warn"):
                print("    → %s" % item.get("fix"))
        return 0 if not [c for c in bad if c.get("level") == "error"] else 1
    # doctor 失败时退一步：至少报桥和端口视图
    ports = _ports()
    print("doctor 不可用（HTTP %d），用 ports 兜底：%d 个口" % (code, len(ports)))
    return cmd_status(args)


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="serial", description="把 Windows COM 接管成 WSL 下的 PTY 路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="已接管的串口：路径/COM/速率/帧/归属")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("use", help="接管一个 COM，返回 WSL 路径")
    p.add_argument("com", help="如 COM9")
    p.add_argument("--rate", type=int, help="波特率，缺省 115200")
    p.add_argument("--id", help="自定义 id（缺省 = COM 名）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_use)

    p = sub.add_parser("baud", help="只改波特率，不重启桥")
    p.add_argument("port", help="id 或 COM")
    p.add_argument("rate", type=int)
    p.set_defaults(func=cmd_baud)

    p = sub.add_parser("free", help="交还 COM 给 Windows 工具")
    p.add_argument("port", help="id 或 COM")
    p.set_defaults(func=cmd_free)

    p = sub.add_parser("doctor", help="桥/通道/COM 占用自检")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit as exc:
        message = str(exc)
        if message:
            print("❌ %s" % message)
        return 3


if __name__ == "__main__":
    sys.exit(main())
