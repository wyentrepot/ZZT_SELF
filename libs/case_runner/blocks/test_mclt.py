"""分钟采集块单测（REQS-0061）：把真机走查踩出的三个字节序/前置坑钉死。

覆盖口径
--------
1. **任务配置数据项 = 645 传输序**（坑 ③b）：用例声明显示序 ``02010100``（电压），
   发到线上的数据项必须是 ``00010102``（STA 把帧内数据项**原样当 645 线上 DI** 用）。
   用显示序直接上线 = STA 拿反序 DI 读表 → 电表全回否认 → 上报永远出不来。
2. **档案关联地址 = CCO 存储序**（坑 ②）：``meter_addr=123456789012`` 必须以
   ``129078563412`` 上线（archive_addr_of 单一换算）——关联处理把 STA 地址整字节
   反序查设备表，645 线上序永远 offline。
3. **回显结果码判定**：0=PASS；2/4=FAIL（detail 点名 重复/越界）；任务号不匹配=FAIL。
4. **位图对账按 bit**：期望在位/期望不在位（删任务后复查）两向都判。
5. **wait_report 用真机 06H-F230 原帧**（2026-12-25 台架实测帧）钉字段解析：
   任务号/表地址/协议/冻结时刻/内嵌 645 应答帧数。
6. **电表冻结数据注册**：逐项 set；一项失败 → unknown（台架配置问题，不是链路结论）。

全部脱离台架：脚本化替身 + 手工构造与真机同构的本地帧（68 L C R(5) seq AFN DT(2)
app CS 16，L=整帧长度）。
"""

from __future__ import annotations

import copy

import pytest

from case_runner.blocks import mclt
from case_runner.core.executor import RunContext
from case_runner.core.expect import OBS_INVALID_PARAM, OBS_TIMEOUT
from case_runner.core.models import (
    BLOCK_FAIL,
    BLOCK_PASS,
    BLOCK_SKIPPED,
    BLOCK_UNKNOWN,
    Health,
)
from case_runner.core.registry import clear_registries

# 真实换算（单一实现处，测试只调用不复制）
from case_runner.blocks.common import archive_addr_of


# --------------------------------------------------------------------------- #
# 脚手架
# --------------------------------------------------------------------------- #

class FakeSimcon:
    """脚本化模拟集中器能力：按序返回预设 verify 结果，记录 calls。"""

    name = "simcon"

    def __init__(self, *results, health=None):
        self.results = list(results)
        self.calls: list[list[dict]] = []
        self.health = health if health is not None else Health(ok=True, reason="fake")
        self._job_seq = 0

    def probe(self):
        return self.health

    def verify(self, steps):
        self.calls.append([copy.deepcopy(s) for s in steps])
        if not self.results:
            raise AssertionError("FakeSimcon: verify 调用次数超出脚本")
        self._job_seq += 1
        out = self.results.pop(0)
        return copy.deepcopy(out) if isinstance(out, dict) else out

    def close(self):
        return {"ok": True}


class FakeSimeter:
    """脚本化模拟电表能力：记录 data_set 调用，按脚本返回。"""

    name = "simeter"

    def __init__(self, *results, health=None):
        self.results = list(results)
        self.calls: list[dict] = []
        self.health = health if health is not None else Health(ok=True, reason="fake")

    def probe(self):
        return self.health

    def data_set(self, *, di, value):
        self.calls.append({"di": di, "value": value})
        out = self.results.pop(0) if self.results else {"ok": True}
        return copy.deepcopy(out) if isinstance(out, dict) else {"ok": bool(out)}


def ctx_with(**caps) -> RunContext:
    return RunContext(extras=dict(caps))


def action_of(afn, fn, **params) -> dict:
    return {"afn": afn, "fn": fn, "params": params}


def local_frame(afn: int, dt: tuple, app: bytes, *, up: bool = True,
                seq: int = 0x19) -> str:
    """按 CCO 本地帧布局拼一帧：68 L(2) C R(5) seq AFN DT(2) app CS 16，L=整帧长。"""
    body = bytearray()
    body += b"\x68"
    total = 1 + 2 + 1 + 5 + 1 + 1 + 2 + len(app) + 1 + 1
    body += total.to_bytes(2, "little")
    body.append(0x83 if up else 0x43)
    body += bytes([0x00, 0x00, 0x40, 0x00, 0x00])
    body.append(seq & 0xFF)
    body.append(afn)
    body += bytes(dt)
    body += app
    cs = sum(body) & 0xFF
    body.append(cs)
    body.append(0x16)
    return body.hex()


def ok_job(step_result: dict) -> dict:
    return {"ok": True, "job_id": "job-test", "state": "succeeded",
            "steps": [step_result]}


def matched_step(matched_hex: str) -> dict:
    return {"result": "pass", "matched": matched_hex,
            "sent_hex": "00", "parsed": {"raw_hex": matched_hex.replace(" ", "")},
            "reason": "", "name": "s"}


@pytest.fixture(autouse=True)
def _registries():
    clear_registries()
    mclt.register()
    yield
    clear_registries()


# 真机 06H-F230 原帧（2026-12-25 10:29 实测；任务 1 / 表 123456789012 / 电压电流）
REAL_REPORT_HEX = (
    "68 44 00 C3 00 00 40 00 00 19 06 20 1C 01 12 34 56 78 90 12 02 00 31 10 25 12 26 "
    "25 00 68 12 34 56 78 90 12 68 91 06 33 34 34 35 36 55 78 16 "
    "68 12 34 56 78 90 12 68 91 07 33 34 35 35 58 47 33 C1 16 78 16"
)


# --------------------------------------------------------------------------- #
# ① task_config：数据项传输序 + 回显结果码
# --------------------------------------------------------------------------- #

def test_task_config_converts_di_to_wire_order():
    """钉子（坑③b）：显示序 02010100 必须以传输序 00010102 上线。"""
    cap = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([1, 1, 2, 1, 0])))))
    out = mclt.block_task_config(action_of(0x11, 231, task_no=1, protocol=2,
                                          cycle_min=1,
                                          items=[{"di": "02010100", "reply_len": 4},
                                                 {"di": "02020100", "reply_len": 4}]),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS
    sent = cap.calls[0][0]["send"]["params"]
    assert sent["items"][0]["item"] == "00010102", sent
    assert sent["items"][1]["item"] == "00010202", sent
    assert sent["cycle_min"] == 1 and sent["task_no"] == 1


def test_task_config_success_and_reject():
    cfg_echo = bytes([1, 1, 2, 1, 0])
    cap = FakeSimcon(ok_job(matched_step(local_frame(0x11, (0x40, 0x1C), cfg_echo))))
    out = mclt.block_task_config(action_of(0x11, 231), ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS
    assert out.observation.values["配置结果"] == "成功"

    cap2 = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([1, 1, 2, 1, 4])))))
    out2 = mclt.block_task_config(action_of(0x11, 231), ctx=ctx_with(simcon=cap2))
    assert out2.state == BLOCK_FAIL
    assert "越界" in out2.detail


def test_task_config_task_no_mismatch_fails():
    cap = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([2, 1, 2, 1, 0])))))
    out = mclt.block_task_config(action_of(0x11, 231, task_no=1),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "任务号" in out.detail


def test_task_config_param_errors_are_unknown():
    cap = FakeSimcon()
    for params in ({"task_no": 0}, {"task_no": 16}, {"task_no": 1, "cycle_min": 0},
                   {"task_no": 1, "cycle_min": 61}, {"task_no": 1, "protocol": 5},
                   {"task_no": 1, "items": [{"di": "0201"}]}):
        out = mclt.block_task_config(action_of(0x11, 231, **params),
                                     ctx=ctx_with(simcon=cap))
        assert out.state == BLOCK_UNKNOWN, params
        assert out.observation.reason_code == OBS_INVALID_PARAM, params


def test_task_config_wrong_afn_fn_rejected():
    out = mclt.block_task_config(action_of(0x10, 231), ctx=ctx_with(simcon=FakeSimcon()))
    assert out.state == BLOCK_UNKNOWN


# --------------------------------------------------------------------------- #
# ② task_archive：地址换算口径 + 在网判据（盲测缺口根拦）
# --------------------------------------------------------------------------- #

def device_table_frame(online_addr_hex: str) -> str:
    """构造 10H-F2 设备表帧：三条目，指定地址的条目给在网属性（D1 50）。"""
    entries = bytearray(b"\x00\x03\x00\x03")  # 头（total/条数，本块只扫条目不读头）
    for addr_hex, attr in (("999968680000", b"\x0f\x10"),
                           (online_addr_hex, b"\xd1\x50"),
                           ("129078563412", b"\x0f\x10")):
        entries += bytes.fromhex(addr_hex) + attr
    return local_frame(0x10, (0x02, 0x00), bytes(entries))


def test_task_archive_converts_to_archive_order():
    """钉子（坑②）：123456789012 必须以 129078563412 上线（CCO 存储序），
    且关联回 0 后设备表里该地址条目为在网属性 → 才判 pass。"""
    cap = FakeSimcon(
        ok_job(matched_step(local_frame(0x11, (0x80, 0x1C), bytes([1, 0])))),
        ok_job(matched_step(device_table_frame("123456789012"))),
    )
    out = mclt.block_task_archive(action_of(0x11, 232, task_no=1,
                                            meter_addr="123456789012"),
                                  ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS, out.detail
    sent = cap.calls[0][0]["send"]["params"]
    assert sent["meters"] == ["129078563412"], sent
    assert sent["meters"][0] == archive_addr_of("123456789012")
    # 在网核对帧确实发出去了（第二个 verify 调用）
    assert cap.calls[1][0]["send"]["fn"] == 2


def test_task_archive_reject_names_root_cause():
    cap = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x80, 0x1C), bytes([1, 2])))))
    out = mclt.block_task_archive(action_of(0x11, 232, task_no=1,
                                            meter_addr="123456789012"),
                                  ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "设备表" in out.detail


def test_task_archive_offline_entry_fails():
    """盲测缺口钉子：回显结果码 0 但条目是离线属性 → FAIL（不收空确认）。"""
    cap = FakeSimcon(
        ok_job(matched_step(local_frame(0x11, (0x80, 0x1C), bytes([1, 0])))),
        # 设备表里 123456789012 条目给离线属性（模拟「方向错关联到离线条目」）
        ok_job(matched_step(device_table_frame("000000000000"))),
    )
    out = mclt.block_task_archive(action_of(0x11, 232, task_no=1,
                                            meter_addr="123456789012"),
                                  ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL, out.detail
    assert "离线" in out.detail
    assert "二次换算" in out.detail


def test_task_archive_entry_missing_fails():
    cap = FakeSimcon(
        ok_job(matched_step(local_frame(0x11, (0x80, 0x1C), bytes([1, 0])))),
        ok_job(matched_step(device_table_frame("999968680000"))),  # 表里没有目标地址
    )
    out = mclt.block_task_archive(action_of(0x11, 232, task_no=1,
                                            meter_addr="123456789012"),
                                  ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "找不到条目" in out.detail


def test_task_archive_online_undetermined_is_unknown():
    """核对步不可判定（超时/环境）→ unknown，不当作成功。"""
    cap = FakeSimcon(
        ok_job(matched_step(local_frame(0x11, (0x80, 0x1C), bytes([1, 0])))),
        {"ok": False, "error": "poll_timeout", "detail": "预算用尽"},
    )
    out = mclt.block_task_archive(action_of(0x11, 232, task_no=1,
                                            meter_addr="123456789012"),
                                  ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_UNKNOWN
    assert "宁可拦下" in out.detail


# --------------------------------------------------------------------------- #
# ③ task_query：位图按 bit 对账
# --------------------------------------------------------------------------- #

BITMAP_ECHO = bytes([1]) + (0x02).to_bytes(4, "little")  # 总数 1，bit1


def test_task_query_present_pass():
    cap = FakeSimcon(ok_job(matched_step(local_frame(0x10, (0x20, 0x1C), BITMAP_ECHO))))
    out = mclt.block_task_query(action_of(0x10, 230, task_nos=[1]),
                                ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS
    assert out.observation.values["在位任务"] == [1]
    assert out.observation.values["任务位图"] == "0x00000002"


def test_task_query_missing_fails():
    cap = FakeSimcon(ok_job(matched_step(local_frame(0x10, (0x20, 0x1C), BITMAP_ECHO))))
    out = mclt.block_task_query(action_of(0x10, 230, task_nos=[1, 2]),
                                ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "位图对账失败" in out.detail


def test_task_query_expect_absent():
    cap = FakeSimcon(ok_job(matched_step(local_frame(0x10, (0x20, 0x1C), BITMAP_ECHO))))
    out = mclt.block_task_query(action_of(0x10, 230, task_nos=[1], expect_absent=True),
                                ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "仍在位" in out.detail

    cap2 = FakeSimcon(ok_job(matched_step(local_frame(
        0x10, (0x20, 0x1C), bytes([0]) + b"\x00" * 4))))
    out2 = mclt.block_task_query(action_of(0x10, 230, task_nos=[1], expect_absent=True),
                                 ctx=ctx_with(simcon=cap2))
    assert out2.state == BLOCK_PASS


# --------------------------------------------------------------------------- #
# ④ task_delete
# --------------------------------------------------------------------------- #

def test_task_delete_single_and_all():
    cap = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([1, 0, 2, 0, 0])))))
    out = mclt.block_task_delete(action_of(0x11, 231, task_no=1),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS
    assert cap.calls[0][0]["send"]["params"]["task_no"] == 1

    cap2 = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([255, 0, 2, 0, 0])))))
    out2 = mclt.block_task_delete(action_of(0x11, 231, all=True),
                                  ctx=ctx_with(simcon=cap2))
    assert out2.state == BLOCK_PASS
    assert cap2.calls[0][0]["send"]["params"]["task_no"] == 0xFF


def test_task_delete_not_exist_counts_as_deleted():
    cap = FakeSimcon(ok_job(matched_step(local_frame(
        0x11, (0x40, 0x1C), bytes([1, 0, 2, 0, 1])))))
    out = mclt.block_task_delete(action_of(0x11, 231, task_no=1),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS


# --------------------------------------------------------------------------- #
# ⑤ wait_report：真机 06H-F230 原帧钉解析
# --------------------------------------------------------------------------- #

def test_wait_report_parses_real_bench_frame():
    cap = FakeSimcon(ok_job(matched_step(REAL_REPORT_HEX)))
    out = mclt.block_wait_report(action_of(0x06, 230, task_no=1,
                                           meter_addr="123456789012"),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_PASS, out.detail
    v = out.observation.values
    assert v["任务号"] == 1
    assert v["表地址"] == "123456789012"
    assert v["协议"] == 2
    assert v["内嵌645应答帧数"] == 2
    assert v["冻结时刻"].startswith("00:31:10"), v["冻结时刻"]  # 真机整分冻结点 10:31:00
    assert "recv_only" in cap.calls[0][0]


def test_wait_report_timeout_is_fail_with_hints():
    cap = FakeSimcon({"ok": True, "job_id": "j", "state": "succeeded",
                      "steps": [{"result": "fail", "matched": "",
                                 "reason": "超时", "name": "s"}]})
    out = mclt.block_wait_report(action_of(0x06, 230, task_no=1),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert out.observation.reason_code == OBS_TIMEOUT
    assert "时钟闸" in out.detail


def test_wait_report_task_mismatch_fails():
    cap = FakeSimcon(ok_job(matched_step(REAL_REPORT_HEX)))
    out = mclt.block_wait_report(action_of(0x06, 230, task_no=2),
                                 ctx=ctx_with(simcon=cap))
    assert out.state == BLOCK_FAIL
    assert "任务号" in out.detail


def test_wait_report_timeout_capped():
    cap = FakeSimcon(ok_job(matched_step(REAL_REPORT_HEX)))
    mclt.block_wait_report(action_of(0x06, 230, task_no=1, timeout_s=600),
                           ctx=ctx_with(simcon=cap))
    assert cap.calls[0][0]["expect_timeout"] <= mclt.WAIT_REPORT_MAX_S


# --------------------------------------------------------------------------- #
# ⑥ meter_frozen_prepare
# --------------------------------------------------------------------------- #

def test_frozen_prepare_sets_default_items():
    cap = FakeSimeter()
    out = mclt.block_meter_frozen_prepare(action_of(0x00, 1), ctx=ctx_with(simeter=cap))
    assert out.state == BLOCK_PASS
    assert [c["di"] for c in cap.calls] == ["02010100", "02020100"]


def test_frozen_prepare_failure_is_unknown_not_fail():
    cap = FakeSimeter({"ok": False, "error": "http_500"})
    out = mclt.block_meter_frozen_prepare(action_of(0x00, 1), ctx=ctx_with(simeter=cap))
    assert out.state == BLOCK_UNKNOWN
    assert "台架配置问题" in out.detail


def test_frozen_prepare_bad_di_rejected():
    out = mclt.block_meter_frozen_prepare(
        action_of(0x00, 1, items=[{"di": "0201", "value": "1"}]),
        ctx=ctx_with(simeter=FakeSimeter()))
    assert out.state == BLOCK_UNKNOWN
