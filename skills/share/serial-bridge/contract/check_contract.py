#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""contract.json 一致性校验。

只校验契约自身是否自洽（端点/错误码/状态机/权限矩阵互相对得上），
不碰宿主与串口，纯 WSL 可跑：

    python3 skills/share/serial-bridge/contract/check_contract.py
    python3 skills/share/serial-bridge/contract/check_contract.py --contract <path>

退出码：0 全过；1 有错。P1 代码就位后可加 --code 做实现一致性核对。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONTRACT = HERE / "contract.json"

REQUIRED_TOP = ("contract_version", "transport", "permissions", "permission_matrix",
                "endpoints", "errors", "states", "backoff", "config",
                "status_file", "blocked_file", "invariants")


def check(contract: dict) -> list:
    """返回错误列表；空列表即通过。"""
    bad = []

    def err(msg):
        bad.append(msg)

    for key in REQUIRED_TOP:
        if key not in contract:
            err("缺顶层字段 %s" % key)
    if bad:
        return bad

    if not isinstance(contract["contract_version"], int) or contract["contract_version"] < 1:
        err("contract_version 必须是 >=1 的整数")

    roles = set(contract["permissions"].keys())
    methods = {"GET", "POST", "PATCH", "DELETE"}

    # ---- 错误码 ----
    codes = {}
    for item in contract["errors"]:
        code = item.get("code")
        if not code:
            err("errors 里有条目没有 code")
            continue
        if code in codes:
            err("错误码重复：%s" % code)
        codes[code] = item
        http = item.get("http", "MISSING")
        if http is not None and not isinstance(http, int):
            err("%s 的 http 必须是整数或 null" % code)
        if not str(item.get("trigger") or "").strip():
            err("%s 缺 trigger" % code)
        if not str(item.get("wsl_action") or "").strip():
            err("%s 缺 wsl_action" % code)

    # ---- 端点 ----
    seen_ids, seen_routes = set(), set()
    endpoints = []
    for ep in contract["endpoints"]:
        eid = ep.get("id")
        method = ep.get("method")
        path = ep.get("path")
        endpoints.append(ep)
        if not eid:
            err("端点缺 id：%s %s" % (method, path))
        elif eid in seen_ids:
            err("端点 id 重复：%s" % eid)
        seen_ids.add(eid)
        if method not in methods:
            err("%s 的 method 非法：%s" % (eid or path, method))
        if not str(path or "").startswith("/api/"):
            err("%s 的 path 必须以 /api/ 开头：%s" % (eid or path, path))
        route = "%s %s" % (method, path)
        if route in seen_routes:
            err("端点重复：%s" % route)
        seen_routes.add(route)
        if ep.get("caller") not in roles:
            err("%s 的 caller 不在 permissions 里：%s" % (eid or route, ep.get("caller")))
        for code in ep.get("errors") or []:
            if code not in codes:
                err("%s 引用了未定义的错误码 %s" % (eid or route, code))
        resp = ep.get("response")
        if not isinstance(resp, dict):
            err("%s 的 response 必须是对象" % (eid or route))
        elif "contract_version" not in resp:
            err("%s 的 response 缺 contract_version" % (eid or route))
        if method == "GET" and ep.get("request") not in (None, {}):
            err("%s 是 GET，不该有请求体" % (eid or route))
        if method == "POST" and not isinstance(ep.get("request"), dict):
            err("%s 是 POST，request 必须是对象" % (eid or route))

    # ---- 权限矩阵 ----
    matrix = contract["permission_matrix"]
    mroute = {}
    for row in matrix:
        route = row.get("endpoint")
        if route in mroute:
            err("权限矩阵重复行：%s" % route)
        mroute[route] = row
    missing = seen_routes - set(mroute)
    extra = set(mroute) - seen_routes
    for route in sorted(missing):
        err("权限矩阵缺端点：%s" % route)
    for route in sorted(extra):
        err("权限矩阵多出端点：%s" % route)
    for route, row in mroute.items():
        for role in roles:
            if role not in row:
                err("权限矩阵 %s 缺角色 %s" % (route, role))
    for ep in endpoints:
        route = "%s %s" % (ep.get("method"), ep.get("path"))
        row = mroute.get(route)
        if row and ep.get("caller") in roles and row.get(ep["caller"]) is not True:
            err("%s 的 caller=%s 却在权限矩阵里被拒" % (route, ep.get("caller")))
    for ep in endpoints:
        route = "%s %s" % (ep.get("method"), ep.get("path"))
        if ep.get("id") in ("block", "unblock"):
            row = mroute.get(route) or {}
            if row.get("wsl") is not False:
                err("%s 必须对 wsl 关闭（人工否决闸门）" % route)

    # 禁用闸门必须落在 open 上，否则 blocked 只是面板上一个标记
    open_ep = next((ep for ep in endpoints if ep.get("id") == "open"), None)
    if open_ep is None:
        err("契约里没有 open 端点")
    elif "COM_BLOCKED" not in (open_ep.get("errors") or []):
        err("open 端点必须声明 COM_BLOCKED，禁用闸门才有效")

    # ---- 状态机 ----
    for name, machine in contract["states"].items():
        values = machine.get("values") or []
        if not values:
            err("状态机 %s 没有 values" % name)
            continue
        if machine.get("initial") not in values:
            err("状态机 %s 的 initial 不在 values 里" % name)
        for tr in machine.get("transitions") or []:
            if tr.get("from") not in values:
                err("状态机 %s 出现未定义 from：%s" % (name, tr.get("from")))
            if tr.get("to") not in values:
                err("状态机 %s 出现未定义 to：%s" % (name, tr.get("to")))
            if not str(tr.get("event") or "").strip():
                err("状态机 %s 有转移没有 event" % name)
    for key in ("blocked", "absent", "busy", "error", "agent_down"):
        if key not in contract["states"]["port"]["values"]:
            err("port 状态机缺 %s（WSL 侧状态文件要用）" % key)

    # ---- 退避表 ----
    for code, rule in (contract["backoff"] or {}).items():
        if code not in codes:
            err("backoff 引用了未定义的错误码 %s" % code)
        if rule.get("retry") is False and not rule.get("reason"):
            err("backoff %s 关闭重试但没写 reason" % code)
        if rule.get("retry") is not False:
            if not isinstance(rule.get("first_ms"), int):
                err("backoff %s 缺 first_ms" % code)
            if not isinstance(rule.get("max_ms"), int):
                err("backoff %s 缺 max_ms" % code)
            elif isinstance(rule.get("first_ms"), int) and rule["first_ms"] > rule["max_ms"]:
                err("backoff %s 的 first_ms 大于 max_ms" % code)

    # ---- 文件契约 ----
    blocked = contract["blocked_file"]
    if "blocked" not in (blocked.get("schema") or {}):
        err("blocked_file.schema 缺 blocked 表")
    if not blocked.get("writer"):
        err("blocked_file 没写谁是写者")
    status = contract["status_file"]
    for field in ("state", "last_error_code", "rx_bytes", "tx_bytes"):
        if field not in status.get("port_fields", []):
            err("status_file.port_fields 缺 %s" % field)
    if status.get("append_only") is not True:
        err("status_file 必须是只追加（旧字段不能删）")

    return bad


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="契约自洽校验")
    ap.add_argument("--contract", default=str(DEFAULT_CONTRACT))
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    path = Path(args.contract)
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("找不到契约文件：%s" % path)
        return 1
    except ValueError as exc:
        print("契约不是合法 JSON：%s" % exc)
        return 1

    bad = check(contract)
    if bad:
        print("契约校验失败，%d 项：" % len(bad))
        for line in bad:
            print("  - %s" % line)
        return 1
    if not args.quiet:
        print("契约校验通过：v%s，%d 个端点，%d 个错误码，%d 个状态机"
              % (contract["contract_version"], len(contract["endpoints"]),
                 len(contract["errors"]), len(contract["states"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
