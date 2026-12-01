# -*- coding: utf-8 -*-
"""契约自洽校验器的测试：证明它真的会拒绝坏契约。"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTRACT_DIR = HERE.parent / "contract"
spec = importlib.util.spec_from_file_location("check_contract", CONTRACT_DIR / "check_contract.py")
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

CONTRACT = json.loads((CONTRACT_DIR / "contract.json").read_text(encoding="utf-8"))


def mutate(**changes):
    data = copy.deepcopy(CONTRACT)
    data.update(changes)
    return data


def test_shipped_contract_passes():
    assert cc.check(CONTRACT) == []


def test_cli_returns_zero():
    assert cc.main(["--quiet"]) == 0


def test_missing_error_definition_caught():
    data = copy.deepcopy(CONTRACT)
    data["errors"] = [e for e in data["errors"] if e["code"] != "COM_BUSY"]
    bad = cc.check(data)
    assert any("未定义的错误码 COM_BUSY" in m for m in bad), bad


def test_open_must_be_blocked_aware():
    """open 端点的错误码里必须含 COM_BLOCKED，否则禁用闸门形同虚设。"""
    data = copy.deepcopy(CONTRACT)
    for ep in data["endpoints"]:
        if ep["id"] == "open":
            ep["errors"] = [c for c in ep["errors"] if c != "COM_BLOCKED"]
    bad = cc.check(data)
    assert any("COM_BLOCKED" in m for m in bad), bad


def test_permission_matrix_missing_row_caught():
    data = copy.deepcopy(CONTRACT)
    data["permission_matrix"] = data["permission_matrix"][:-1]
    bad = cc.check(data)
    assert any("权限矩阵缺端点" in m for m in bad), bad


def test_wsl_must_not_block():
    data = copy.deepcopy(CONTRACT)
    for row in data["permission_matrix"]:
        if row["endpoint"].endswith("/agent/block"):
            row["wsl"] = True
    bad = cc.check(data)
    assert any("必须对 wsl 关闭" in m for m in bad), bad


def test_bad_state_transition_caught():
    data = copy.deepcopy(CONTRACT)
    data["states"]["port"]["transitions"].append({"from": "idle", "event": "x", "to": "nowhere"})
    bad = cc.check(data)
    assert any("未定义 to" in m for m in bad), bad


def test_status_must_stay_append_only():
    data = copy.deepcopy(CONTRACT)
    data["status_file"]["append_only"] = False
    bad = cc.check(data)
    assert any("只追加" in m for m in bad), bad


def test_get_with_body_caught():
    data = copy.deepcopy(CONTRACT)
    for ep in data["endpoints"]:
        if ep["method"] == "GET":
            ep["request"] = {"oops": 1}
            break
    bad = cc.check(data)
    assert any("GET" in m and "请求体" in m for m in bad), bad
