"""抄表两条用例（REQS-0042 v9 **D9-1 / D9-2**）：日常主线与首次组网**拆开**。

真机实测驱动（2026-11-23）：**复位 STA 后链路恢复要十几分钟量级**（16:20 复位 → 16:45
才恢复到 2.5s；17:18 复位 → 30 分钟后表口仍静默），而读取本身只要 2.3–2.6s。且
``nwk.topology`` 在复位后**立刻就能通过**（CCO 节点计数残留）——**「组网判定通过」≠
「链路可用」**。所以「复位」不能塞在日常回归里，一条用例也承担不了两种节奏：

=============================  =============================================
用例                           结构
=============================  =============================================
``meter_daily``（**不复位**）   引用零碎①档案 → ②组网 + 内联绑表 + 引用零碎③抄表（电能/电压）
``meter_first_join``（**含复位**） 复位 → 引用零碎①→②→绑表→引用零碎③

REQS-0044（2026-11-24）重构：判据归位——抄表类块只报观测，「有值且可解」由步骤
expect 判，不再比对 1234.56/220.1 真值（§8.1 第4条）。
REQS-0059（2026-12-24）分层重构：建档+查档上收零碎①（archive_ready）、组网判定上收
零碎②（nwk_onnet）、点抄判据上收零碎③（meter_read_single）；流程只写引用与内联绑表，
判据单一事实源（引用步禁 expect）；前置边界（组网前必有档案下发）由 requires_before
声明、loader 逐引用点校验。
=============================  =============================================

用户裁决（v9）：**拆成两条用例**；D9-2 方案映射 ``meter_smoke_min=[bench_ready,
meter_daily]``、``smoke_meter=[bench_ready, meter_first_join]``。旧的单条 ``meter_read``
（复位 + 档案 + 组网 + 绑表 + 抄表 5 动作 6 步）已删除，语义被上面两条完整覆盖。

**关键断言**（本文件的核心守卫）：``meter_daily`` **不得**含 ``reset.sta``；
``meter_first_join`` **必须**含 ``reset.sta`` 且复位排在第一步。

覆盖：

1. 两条用例均可加载：``plan`` 5 步 / 6 步、step id 唯一、引用的块/事实都存在
   （``problems == []``）；
2. 块序列与顺序被钉死；``on_fail`` 全为 ``stop``；``needs`` 分别只含
   ``bench.simcon_online``（daily）/ 再加 ``bench.sta_online``（first_join）；
3. 组网步骤**不得**在用例里改 ``wait_s``（默认 300s 由块给，压小会把「还在入网」判成
   假 FAIL）；``meter.addr_probe`` / ``meter.read_645`` 的 ``wait_s`` 延展口**预留但不写进
   plan**（默认 0 = 只探一次）；
4. 同一块 ``meter.read_645`` 两步、DI 不同 → 规划出两个 step，参数互不污染；
5. 645 帧里 DI 的**字节序**用单测锁死（显示序 → 传输序 +33H，``02010100`` → ``33343435``）；
6. 期望值比较口径（浮点 + 相对容差）与「上行数据单元为空」的行为。

**无台架**：不连 8790、不开串口、单测零真实等待。复位 / 档案 / 组网三块的**块级判据**
分别由 ``blocks/test_fix_reset.py``、``blocks/test_archive_nwk.py`` 覆盖；本文件执行段把
它们换成桩（``_stub_non_meter_blocks``），只验证用例编排与表侧三个动作的真判据。
"""

from __future__ import annotations

import json
import pathlib

import pytest

import case_runner.cli as cli
import case_runner.core.executor as executor
from case_runner.blocks import loader
from case_runner.blocks.common import block_action_params, meter_addr_wire
from case_runner.blocks.meter import (
    CONTROL_READ_ADDR,
    build_645_read_frame,
    build_645_request,
    di_echo_hex,
    judge_read_645,
)
from case_runner.capabilities.frames import FramesCapability
from case_runner.core.executor import RunContext, effective_params, execute_case
from case_runner.core.models import (
    BLOCK_FAIL,
    BLOCK_PASS,
    BLOCK_SKIPPED,
    BLOCK_UNKNOWN,
    CaseSpec,
)
from case_runner.core.planner import FactsContext, plan

# --------------------------------------------------------------------------- #
# 两条用例的定稿结构（D9-1 + REQS-0059 分层）
# --------------------------------------------------------------------------- #

DAILY = "meter_daily"
FIRST_JOIN = "meter_first_join"

#: 两条流程共用的两个数值（台架寄存器既有事实）
ENERGY_DI = "00010000"
ENERGY_VALUE = 1234.56
VOLTAGE_DI = "02010100"
VOLTAGE_VALUE = 220.1

#: ``meter_daily``：**不复位**的日常主线（5 步：引用①→引用②→绑表→引用③电能→引用③电压）
DAILY_STEP_IDS = ["s_ref1", "s_ref2", "s3", "s_ref3", "s_ref4"]
DAILY_REFS = ["archive_ready", "nwk_onnet", "meter_read_single", "meter_read_single"]
DAILY_DI_REFS = [ENERGY_DI, VOLTAGE_DI]
DAILY_NEEDS = ["bench.simcon_online"]
DAILY_TAGS = ["meter", "645", "voltage", "daily", "smoke"]

#: ``meter_first_join``：**含复位**的首次组网（6 步：复位→引用①→引用②→绑表→引用③×2）
JOIN_STEP_IDS = ["s1", "s_ref1", "s_ref2", "s4", "s_ref3", "s_ref4"]
JOIN_REFS = ["archive_ready", "nwk_onnet", "meter_read_single", "meter_read_single"]
JOIN_NEEDS = ["bench.sta_online", "bench.simcon_online"]
JOIN_TAGS = ["meter", "645", "first-join"]

#: 台架事实：模拟电表脑地址（``case_defaults.meter_addr`` 同值；645 帧地址域不反转）
BENCH_ADDR = "123456789012"

#: 用例里**显式钉死**的读等待上限（实测单数据项往返 2.3–2.6s → 15s = 6 倍余量；
#: 显式值存在时块不再查 03H-F7，避免按 t+5s 空等 95s）
READ_EXPECT_TIMEOUT = 15

#: 块级判据另有专项测试覆盖的四个块；执行段用桩替换（只测编排 + 表侧判据）
#: 0044：archive.query 也入桩 —— 查档步已从建档块的双判据拆出，成为独立步骤，
#: 桩回「在档=True」的完整观测（真块判据由 blocks/test_archive_nwk.py 覆盖）
STUBBED_BLOCKS = ("reset.sta", "archive.add", "archive.query", "nwk.topology")

#: ``nwk.topology`` 块声明里的等待上限默认值（用例不得覆盖）
TOPOLOGY_WAIT_S = 300.0

#: 流程内联绑表步的参数覆盖（点抄判据/预算已上收零碎③，见零碎声明测试）
READ_PARAMS = {
    "meter.addr_probe": {"expect_timeout": READ_EXPECT_TIMEOUT},
}

DATA_DIR = pathlib.Path(loader.DATA_DIR)
REAL_FRAMES = FramesCapability()


# --------------------------------------------------------------------------- #
# 隔离：绝不碰真工作台（地址兜底显式关掉）+ 注册表就绪
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def no_bench(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """整个文件默认状态：没有任何工作台地址可被发现。

    - 运行时文件指到 ``tmp_path``（绝不读仓库里那份真实端口文件）；
    - 末档 ``DEFAULT_BASE_URL = ""`` + 清 ``WORKBENCH_BASE`` → 什么都没发现；
    - 顺手重注册领域模块（别的测试可能 ``clear_registries()`` 过）。
    """
    loader.register_domain_modules(strict=False)
    monkeypatch.setattr(cli, "RUNTIME_FILE", tmp_path / "runtime" / "workbench.json")
    monkeypatch.setattr(cli, "DEFAULT_BASE_URL", "")
    monkeypatch.delenv(cli.ENV_BASE_URL, raising=False)
    monkeypatch.delenv("WORKBENCH_BASE", raising=False)


@pytest.fixture
def stub_non_meter_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """把复位 / 档案 / 组网三块换成 pass 桩（块级判据见各自 ``blocks/test_*.py``）。

    桩打在 ``executor.get_block``（执行器执行前才解析执行体），因此用例声明、规划、
    参数优先级、表侧三个动作仍是**真**实现。``meter_daily`` 不含 ``reset.sta``，桩对它
    无害（不会被调用）。
    """

    real_get_block = executor.get_block

    def fake_get_block(block_id: str):
        if block_id not in STUBBED_BLOCKS:
            return real_get_block(block_id)

        def run(params, ctx=None):  # noqa: ANN001 - 对标块执行体签名
            from case_runner.core.expect import Observation

            if block_id == "archive.query":
                # 查档步（0044 拆出的独立步骤）：回「在档=True」的完整观测，
                # 让步骤期望（eq 在档=true）走求值器判 pass
                return executor.BlockResult(
                    state=BLOCK_UNKNOWN,
                    detail="夹具桩：档案表含目标地址（观测完整）",
                    observation=Observation(
                        values={"总数": 1, "已查条数": 1, "查询地址": "010000000000",
                                "在档": True},
                        complete=True,
                        reason_code="",
                        detail="夹具桩：档案表含目标地址（观测完整）",
                    ),
                )
            return executor.BlockResult(
                state=BLOCK_PASS,
                detail="夹具桩：%s 直接 pass（块级判据由 blocks/test_*.py 覆盖）" % block_id,
            )

        return run

    monkeypatch.setattr(executor, "get_block", fake_get_block)


# --------------------------------------------------------------------------- #
# 素材与工具（帧构造走「与块同口径」的换算，不手写第二套字节序）
# --------------------------------------------------------------------------- #


def bcd_le(digits: str) -> bytes:
    """十进制整数串 → 645 数据域 BCD（**低字节在前**）：``"2201"`` → ``01 22``。"""
    padded = digits if len(digits) % 2 == 0 else "0" + digits
    return bytes(reversed(bytes.fromhex(padded)))


def read_reply_645(
    addr: str, di: str, value_digits: str, *, control: int = 0x91
) -> str:
    """构一帧 645 读数据应答：``68|地址域|68|91|L|DI 传输序 + 数值|CS|16``。

    数据域整段逐字节 +33H（645 数据域加密口径），数值为台架寄存器里那个数的 BCD。
    """
    plain = bytes(reversed(bytes.fromhex(di))) + bcd_le(value_digits)
    data = bytes((byte + 0x33) & 0xFF for byte in plain)
    body = b"\x68" + meter_addr_wire(addr) + bytes([0x68, control, len(data)]) + data
    return (body + bytes([sum(body) & 0xFF, 0x16])).hex().upper()


def read_addr_reply_645(addr: str, comm_addr: str = BENCH_ADDR) -> str:
    """构一帧 645 读通信地址（13H）应答：数据域 6 字节通信地址，**不加 33H**。"""
    data = bytes.fromhex(comm_addr)
    body = b"\x68" + meter_addr_wire(addr) + bytes([0x68, 0x93, len(data)]) + data
    return (body + bytes([sum(body) & 0xFF, 0x16])).hex().upper()


def up_frame_with(inner_hex: str, protocol: int = 2) -> str:
    """把内嵌 645 帧包成 02H-F1 上行帧（用真实门面构帧，只读、不连服务）。"""
    built = REAL_FRAMES.build(
        "1376.2",
        {"afn": "02", "fn": 1,
         "data": {"params": {"protocol": protocol, "payload": inner_hex}}},
    )
    assert built.get("ok"), built
    return str(built["frame_hex"]).upper()


class FakeSimcon:
    """假 simcon：按「请求内嵌 645 帧」回对应的 02H-F1 上行帧（无 HTTP、无台架）。"""

    name = "simcon"

    #: 单测注入虚拟时钟/睡眠：``meter`` 块的 ``poll_hooks`` 会优先读取能力对象上的
    #: ``clock`` / ``sleeper`` —— 因此带 ``wait_s`` 的用例**零真实等待**（实测省 ~180s）。
    clock = staticmethod(lambda: 0.0)
    sleeper = staticmethod(lambda seconds: None)

    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = {key.upper(): value.upper() for key, value in replies.items()}
        self.sent: list[str] = []
        #: 收到过几次「03H-F7 取 t」前置查询（用例显式钉 expect_timeout 后应当为 0）
        self.timeout_queries = 0

    def verify(self, steps, max_poll_seconds=None):  # noqa: ANN001 - 对标能力层签名
        send = steps[0]["send"]
        if str(send.get("afn", "")).upper() == "03":
            # 前置「03H-F7 取 t」查询（REQS-0042 D5-2）：本夹具不模拟该应答，
            # 按「模块不支持该帧」失败 → 块回落到 60s（不污染 ``sent`` 的三个读步）
            self.timeout_queries += 1
            return {"ok": False, "error": "job_not_passed", "detail": "夹具不支持 03H-F7",
                    "steps": [{"result": "fail", "reason": "夹具不支持 03H-F7"}]}
        payload = str(send["params"]["payload"]).upper()
        self.sent.append(payload)
        up = self.replies.get(payload)
        if not up:
            return {"ok": False, "error": "job_not_passed", "detail": "",
                    "steps": [{"result": "fail", "reason": "没有匹配的 02H-F1 上行帧"}]}
        return {"ok": True, "run_id": "run-fake",
                "steps": [{"index": 0, "name": "step", "matched": up, "result": "pass"}]}

    def frames(self, **_kwargs):  # noqa: ANN003
        return {"ok": False, "error": "unused", "entries": []}


def all_yes(_fact_id: str, _params: dict) -> str:
    """事实桩：任何前置事实都算满足（真实探测会连工作台，单测一律不查）。"""
    return "yes"


def block_specs() -> dict:
    return {spec.id: spec for spec in loader.load_blocks()}


def load_case(case_id: str) -> CaseSpec:
    cases = {case.id: case for case in loader.load_cases()}
    assert case_id in cases, "没找到用例声明 %s（现有：%s）" % (case_id, sorted(cases))
    return cases[case_id]


def structure(case_id: str) -> tuple[list[str], list[str], list[str]]:
    """``(step ids, 引用序, 内联块序)``：两条流程用例的结构对照表。"""
    if case_id == DAILY:
        return (DAILY_STEP_IDS, DAILY_REFS, ["meter.addr_probe"])
    return (JOIN_STEP_IDS, JOIN_REFS, ["reset.sta", "meter.addr_probe"])


def payloads_for(_case_id: str = DAILY) -> dict[str, str]:
    """三个读步各自下发的内嵌 645 请求帧（用与块同口径的构帧器算，不手写 hex）。

    两条用例的表侧三步完全相同（同一块、同一份参数），所以只算一份。
    """
    addr13, err13 = build_645_request(
        REAL_FRAMES, addr=BENCH_ADDR, control=CONTROL_READ_ADDR
    )
    assert not err13, err13
    energy, err2 = build_645_read_frame(BENCH_ADDR, ENERGY_DI)
    voltage, err3 = build_645_read_frame(BENCH_ADDR, VOLTAGE_DI)
    assert not err2 and not err3, (err2, err3)
    return {"addr": addr13, "energy": energy, "voltage": voltage}


def fake_bench(*, voltage_digits: str = "2201", energy_digits: str = "00123456"):
    """假台架：三个读步各回一帧 02H-F1（复位/档案/组网是桩，不碰能力层）。"""
    sent = payloads_for()
    simcon = FakeSimcon({
        sent["addr"]: up_frame_with(read_addr_reply_645(BENCH_ADDR)),
        sent["energy"]: up_frame_with(read_reply_645(BENCH_ADDR, ENERGY_DI, energy_digits)),
        sent["voltage"]: up_frame_with(read_reply_645(BENCH_ADDR, VOLTAGE_DI, voltage_digits)),
    })
    return simcon, sent


def run_case(case_id: str, simcon) -> object:
    ctx = RunContext(
        run_id="run-%s" % case_id,
        facts_ctx=FactsContext(probe=all_yes),
        block_specs=block_specs(),
        case_specs={case.id: case for case in loader.load_cases()},
        extras={"simcon": simcon},
    )
    return execute_case(load_case(case_id), ctx)


# --------------------------------------------------------------------------- #
# 1. 声明：两条用例都 5 步 / 6 步、id 唯一、引用的块/事实存在、没有搜表/重启路由
# --------------------------------------------------------------------------- #


def test_declarations_load_without_problems() -> None:
    report = loader.load_all(register_modules=True, require_registered=True)
    assert report.problems == [], "声明问题：\n" + "\n".join(report.problems)
    assert report.ok is True


def test_meter_read_case_is_gone() -> None:
    """D9-1：旧的单条 ``meter_read`` 已删除，语义被两条新用例完整覆盖。"""
    cases = {case.id for case in loader.load_cases()}
    assert "meter_read" not in cases, "meter_read 已被 D9-1 拆成两条用例，不该再存在"
    assert {DAILY, FIRST_JOIN} <= cases


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_case_is_plan_only_with_declared_step_order(case_id: str) -> None:
    case = load_case(case_id)
    step_ids, refs, block_order = structure(case_id)
    assert case.uses_plan is True, "必须用 plan 显式声明（同块两次实例化）"
    assert case.blocks == [], "blocks 是冗余的：plan 已完整表达执行序"
    assert [step.id for step in case.plan] == step_ids
    assert len({step.id for step in case.plan}) == len(step_ids), "step id 必须唯一"
    assert [step.block for step in case.plan if step.block] == block_order, (
        "%s 的内联块序被改了：期望 %s" % (case_id, block_order)
    )
    assert [step.procedure for step in case.plan if step.procedure] == refs, (
        "%s 的引用序被改了：期望 %s" % (case_id, refs)
    )
    for step in case.plan:
        # REQS-0059：block/procedure 恰好二选一；引用步禁 expect（判据单一事实源）
        assert bool(step.block) != bool(step.procedure), step.id
        if step.procedure:
            assert not step.expect, (step.id, "引用步不得自带 expect")
    assert all(step.on_fail == "stop" for step in case.plan), "每步 on_fail 必须显式 stop"


def test_meter_daily_has_no_reset_step() -> None:
    """★ D9-1 核心守卫：日常主线**不复位** —— 复位是物理副作用，且复位后链路要十几分钟才好。"""
    case = load_case(DAILY)
    used = {step.block for step in case.plan if step.block} | set(case.blocks)
    assert "reset.sta" not in used, (
        "meter_daily 不得含 reset.sta：日常回归不复位（真机实测复位后链路恢复要十几分钟量级，"
        "而读取本身只要 2.3–2.6s）；复位只属于 meter_first_join"
    )
    assert case.needs == DAILY_NEEDS, (
        "不复位就不该依赖 bench.sta_online：needs 只留 bench.simcon_online，实际 %s" % case.needs
    )
    # 144 极简口径（工位 S，2026-11-25）：title 收敛为短名；「不复位」安全口径移到
    # description（清单卡片说明行，仍是一眼可见）
    assert "日常" in case.title, case.title
    assert "不复位" in case.description, case.description


def test_meter_first_join_starts_with_reset() -> None:
    """★ D9-1 核心守卫：首次组网**必须复位**，且复位排在第一步（先复位再建档组网）。"""
    case = load_case(FIRST_JOIN)
    used = {step.block for step in case.plan if step.block} | set(case.blocks)
    assert "reset.sta" in used, (
        "meter_first_join 必须含 reset.sta：用户原话「第一次组网需要复位 sta。之后就按需复位。」"
    )
    assert case.plan[0].block == "reset.sta", (
        "复位必须是第一步：先复位再建档组网，才能避免把复位打断造成的失败算到档案/组网头上"
    )
    assert case.needs == JOIN_NEEDS, (
        "复位要 bench.sta_online，其余动作要 bench.simcon_online，实际 %s" % case.needs
    )
    # 144 极简口径：title 短名化；「含复位」口径移到 description（复位仍是第一步，上方守卫）
    assert "首次组网" in case.title, case.title
    assert "复位" in case.description, case.description


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_has_no_search_meter_or_route_restart(case_id: str) -> None:
    """D6-2：搜表（11H-F5）与重启路由（12H-F1）不是入网手段，禁止进用例。"""
    case = load_case(case_id)
    used = {step.block for step in case.plan if step.block} | set(case.blocks)
    assert "nwk.active_registration" not in used, "搜表块禁止进用例（用户原话「不要多出什么搜表之类的」）"
    assert "nwk.route_restart" not in used, "重启路由是可选路由控制，不是入网手段"
    assert "meter.brain_local" not in used, "表端脑本地对照已移出：用例只做抄表主线"
    _, refs, block_order = structure(case_id)
    assert used == set(block_order), "除了主线动作的块，不许出现别的块：%s" % sorted(used)
    assert {step.procedure for step in case.plan if step.procedure} == set(refs), (
        "除了声明的零碎引用，不许引用别的用例"
    )


def _expanded_block_steps(
    case: CaseSpec, cases_by_id: dict | None = None, depth: int = 0
) -> list:
    """把引用步**展开**成被引用零碎的内联块步序列（递归），用于声明级事实链检查。

    REQS-0059 后流程的块步只挂在内联绑表上，链式事实（档案→组网→绑表→抄读）由
    引用链在运行期经共享事实缓存成立；声明级检查按「展开后的真实执行序」走。
    """
    cases_by_id = cases_by_id or {c.id: c for c in loader.load_cases()}
    out = []
    for step in case.plan:
        if step.block:
            out.append(step)
        elif step.procedure:
            assert depth < 8, f"引用嵌套过深：{case.id}/{step.id}"
            out.extend(
                _expanded_block_steps(cases_by_id[step.procedure], cases_by_id, depth + 1)
            )
    return out


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_references_only_known_blocks_and_facts(case_id: str) -> None:
    known_blocks = {spec.id for spec in loader.load_blocks()}
    known_cases = {case.id for case in loader.load_cases()}
    known_facts = {spec.id for spec in loader.load_facts()}
    case = load_case(case_id)
    assert [
        step.block for step in case.plan if step.block and step.block not in known_blocks
    ] == []
    assert [
        step.procedure
        for step in case.plan
        if step.procedure and step.procedure not in known_cases
    ] == []
    assert [fact for fact in case.needs if fact not in known_facts] == []

    # 展开后的每个块步，其块级 needs 由「用例 needs ∪ 前序步骤 provides」覆盖
    # （REQS-0044 AC-5 事实链：archive.written / nwk.joined / sta.addr_obtained 是运行内
    # 事实，由前序步回写，故意不进用例 needs——它们是链式结论，不是台架预检事实）
    specs = block_specs()
    declared = set(case.needs)
    provided_so_far: set[str] = set()
    for step in _expanded_block_steps(case):
        missing = set(specs[step.block].needs) - declared - provided_so_far
        assert missing == set(), (
            f"步骤 {step.id}（展开自 {case.id}）的块前置事实 {sorted(missing)} "
            "既不在用例 needs、也没有前序步骤 provides（事实链断裂）"
        )
        provided_so_far.update(specs[step.block].provides)


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_carries_the_step_expects_and_params(case_id: str) -> None:
    """判据单一事实源（REQS-0059）：流程内联步才带 expect；引用步不带、只按名透传。

    0044 §4.2 的「判据归步骤」在零碎里仍成立（零碎①②③的判据由
    ``test_cases_declaration`` 的零碎测试钉死）；流程层只钉内联绑表步。
    """
    _, refs, _ = structure(case_id)
    steps = {step.id: step for step in load_case(case_id).plan}
    addr_id = "s3" if case_id == DAILY else "s4"

    # 引用步：无 expect，读步只透传 di
    for step in steps.values():
        if step.procedure:
            assert not step.expect, (step.id, "引用步不得自带 expect（判据继承零碎）")
    dis = [
        step.params.get("di")
        for step in steps.values()
        if step.procedure == "meter_read_single"
    ]
    assert dis == [ENERGY_DI, VOLTAGE_DI], dis

    # 内联绑表步：判据（地址一致）与单次上限口径不变；wait_s 因流程而异（另测）
    def subset(actual: dict, expected: dict) -> None:
        for key, value in expected.items():
            if key == "wait_s":
                continue
            assert actual.get(key) == value, "%s 期望 %r 实际 %r" % (key, value, actual.get(key))

    subset(steps[addr_id].params, READ_PARAMS["meter.addr_probe"])
    assert "expect_value" not in steps[addr_id].params, "13H 只判地址，不判数值"
    fields = [item.get("field") for item in steps[addr_id].expect]
    assert "地址一致" in fields, fields


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_pins_read_wait_budget_and_skips_03h_f7(case_id: str) -> None:
    """内联绑表步显式钉 ``expect_timeout``；点抄预算上收零碎③（REQS-0059）。

    为什么必须钉死：台架 03H-F7 若回 t=90s，每步等待会变成 t+5s=95s，三步就能吃掉
    285s，叠上组网 300s 会顶穿整轮 600s 上限。显式值存在时
    ``resolve_expect_timeout`` 直接返回（**不查 03H-F7**），口径 = 实测往返 2.3–2.6s 的
    6 倍余量。组网预算写死零碎②，流程不再压。
    """
    _, _, _ = structure(case_id)
    steps = {step.id: step for step in load_case(case_id).plan}
    for step_id, step in steps.items():
        if step.block == "meter.addr_probe":
            assert step.params.get("expect_timeout") == READ_EXPECT_TIMEOUT, step_id
        else:
            assert "expect_timeout" not in step.params, (
                f"{step_id} 不该改等待上限：预算/判据归零碎或块默认，引用层只按名透传"
            )

    # 零碎③同样显式钉 15s（判据/预算单一事实源）
    specs = block_specs()
    ctx = RunContext(run_id="r", block_specs=specs)
    frag = load_case("meter_read_single")
    planned = plan(frag, FactsContext(probe=all_yes), block_specs=specs)
    effective = effective_params(specs["meter.read_645"], planned[0], ctx)
    assert float(effective["expect_timeout"]) == float(READ_EXPECT_TIMEOUT)


#: 等待预算（2026-11-23 真机实测：复位后链路恢复≈10 分钟；冷启动存在瞬态）
#: REQS-0059：流程只保留内联绑表的预算（daily 60s / 首次 180s）；组网 300s 在零碎②、
#: 点抄 30s 在零碎③，均由零碎声明测试钉死。
EXPECTED_WAIT_S = {
    DAILY: {"s3": 60},
    FIRST_JOIN: {"s4": 180},
}


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_writes_wait_budget_to_absorb_cold_start(case_id: str) -> None:
    """内联绑表步显式带 ``wait_s``：吸收「桥刚起 / CCO 忙」这类冷启动瞬态。

    为什么现在要写（推翻此前的"延展口先预留"）：真机实测 23% 的冷启动首探会回空帧，
    而重试一次即通过；不给预算就必须人工重跑，违反零参与。
    """
    expected = EXPECTED_WAIT_S[case_id]
    got = {step.id: (step.params or {}).get("wait_s", 0) for step in load_case(case_id).plan}
    for step_id, want in expected.items():
        assert got.get(step_id) == want, (
            "%s 的 %s 等待预算应为 %ss，实际 %r" % (case_id, step_id, want, got.get(step_id))
        )
    # 其余步（复位/引用步）一律不写 wait_s——引用层只按名透传已有参数
    for step_id, value in got.items():
        if step_id not in expected:
            assert value == 0, "%s 的 %s 不该写 wait_s（非等待型步骤）" % (case_id, step_id)


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_plan_does_not_shrink_nwk_wait_budget(case_id: str) -> None:
    """等待预算硬规则：组网预算写死**零碎②**（300s，不得压小）；流程不得内联第二个等待型判据。

    0044 §8.1 第3条口径不变，落点随 REQS-0059 上收：预算的单一事实源在零碎②，
    流程引用即继承；流程层再内联等待型块会造成预算叠加顶穿整轮上限。
    """
    specs = block_specs()
    ctx = RunContext(run_id="r", block_specs=specs)
    frag = load_case("nwk_onnet")
    planned = plan(frag, FactsContext(probe=all_yes), block_specs=specs)
    topology = [item for item in planned if item.block_id == "nwk.topology"]
    assert len(topology) == 1, "零碎②的组网判据必须恰好一个（10H-F21），实际 %d" % len(topology)
    effective = effective_params(specs["nwk.topology"], topology[0], ctx)
    assert float(block_action_params(effective)["wait_s"]) == TOPOLOGY_WAIT_S, (
        "nwk.topology 的 wait_s 必须显式 300s（写死在零碎②）："
        "台架实测一轮入网约 240s，压小会把「还在入网」判成「明确不足」"
    )
    assert "poll_interval_s" not in effective
    # 流程层：组网只经引用②执行，不得再内联等待型块
    case = load_case(case_id)
    waiting_blocks = {"nwk.topology", "nwk.route_status", "nwk.nodes_online"}
    used_waiting = [step.block for step in case.plan if step.block in waiting_blocks]
    assert used_waiting == [], (
        "组网预算已上收零碎②，流程不得再内联等待型判据：%s" % used_waiting
    )


def test_steps_text_documents_five_steps_for_daily() -> None:
    """``meter_daily`` 人读说明 5 段（引用①→引用②/绑表/引用③电能/引用③电压）。"""
    case = load_case(DAILY)
    assert [step.no for step in case.steps] == list(range(1, 6))
    archive, nwk, addr, energy, voltage = case.steps

    assert "archive_ready" in archive.do and "不复位" in archive.do, (
        "第 1 段就要交代本流程不复位（与首次组网区分）"
    )
    assert "nwk_onnet" in nwk.do and "300 秒" in nwk.do, (
        "组网段写明引用零碎②与 300 秒预算"
    )
    assert "13H" in addr.do and "不是抄表" in addr.do and "60s" in addr.do, (
        "13H 回本表地址 ≠ 抄表：文案里必须写明，避免又被当成「抄表通了」"
    )
    assert "正向有功总电能" in energy.do and "数值可解" in energy.expect
    assert "A 相电压" in voltage.do

    assert set(DAILY_TAGS) <= set(case.tags), case.tags
    for action in ("档案", "组网", "绑表", "抄表"):
        assert action in case.description, "描述要能一眼看出动作：缺 %r" % action


def test_steps_text_documents_six_steps_for_first_join() -> None:
    """``meter_first_join`` 人读说明 6 段（复位 + 引用①② + 绑表 + 引用③×2）。"""
    case = load_case(FIRST_JOIN)
    assert [step.no for step in case.steps] == list(range(1, 7))
    reset, archive, nwk, addr, energy, voltage = case.steps

    assert "复位" in reset.do and "重启指纹" in reset.expect
    assert "十几分钟" in reset.do, (
        "复位步要写明真机教训：复位后链路恢复要十几分钟量级（D9-1 的实测依据）"
    )
    assert "archive_ready" in archive.do
    assert "nwk_onnet" in nwk.do and "残留" in nwk.expect, (
        "组网段必须写明「拓扑立刻通过 ≠ 链路可用」（CCO 节点计数残留）"
    )
    assert "13H" in addr.do and "180s" in addr.do, (
        "绑表步等待预算 180s 写死在本流程（复位后链路恢复分钟级）"
    )
    assert "正向有功总电能" in energy.do and "数值可解" in energy.expect
    assert "A 相电压" in voltage.do

    assert set(JOIN_TAGS) <= set(case.tags), case.tags
    for action in ("复位", "组网", "绑表", "抄表"):
        assert action in case.description, "描述要能一眼看出动作：缺 %r" % action
    assert "建档" in case.description, "建档（档案下发）要出现在描述里"


@pytest.mark.parametrize("file_name", ["meter_daily.json", "meter_first_join.json"])
def test_case_json_still_carries_no_frame_hex(file_name: str) -> None:
    """用例只做编排：DI / 期望值是参数，不是帧 hex（全局门禁的同口径补测）。"""
    raw = json.loads((DATA_DIR / "cases" / file_name).read_text(encoding="utf-8"))
    text = json.dumps(raw, ensure_ascii=False)
    assert "68123456789012681104" not in text
    assert all(isinstance(entry, dict) for entry in raw["plan"])


# --------------------------------------------------------------------------- #
# 2. 规划：步序、同块两步参数互不污染
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_planner_yields_steps_in_declared_order(case_id: str) -> None:
    step_ids, refs, block_order = structure(case_id)
    specs = block_specs()
    planned = plan(load_case(case_id), FactsContext(probe=all_yes), block_specs=specs)
    assert [item.step_id for item in planned] == step_ids
    assert [item.procedure_id for item in planned if item.procedure_id] == refs
    assert [item.block_id for item in planned if not item.procedure_id] == block_order
    assert all(item.runnable for item in planned)


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_planner_yields_two_read_refs_with_own_params(case_id: str) -> None:
    """同一零碎被引用两次，引用参数（di）互不污染；块声明只写一份默认 di。"""
    specs = block_specs()
    planned = plan(load_case(case_id), FactsContext(probe=all_yes), block_specs=specs)
    read_refs = [item for item in planned if item.procedure_id == "meter_read_single"]
    assert [item.params.get("di") for item in read_refs] == [ENERGY_DI, VOLTAGE_DI]

    # 零碎③自身声明层只写一份默认 di（00010000）；引用层各自覆盖
    frag = load_case("meter_read_single")
    frag_planned = plan(frag, FactsContext(probe=all_yes), block_specs=specs)
    read_spec = specs["meter.read_645"]
    ctx = RunContext(run_id="r", block_specs=specs)
    assert effective_params(read_spec, frag_planned[0], ctx)["di"] == ENERGY_DI
    assert read_spec.action["params"]["di"] == ENERGY_DI


def test_step_params_override_does_not_leak_across_same_block_steps() -> None:
    """``ctx.step_params``（D3-2 第 3 层）只改指定步骤，同块另一步保持原样。

    REQS-0059 后流程里同块多步的场景收进了 ``archive_multi``（同块两次实例化、
    各带不同表地址），参数不污染的口径在这里继续锁死。
    """
    specs = block_specs()
    planned = plan(load_case("archive_multi"), FactsContext(probe=all_yes), block_specs=specs)
    assert len(planned) == 2
    first, second = planned
    ctx = RunContext(run_id="r", block_specs=specs)
    ctx.step_params[second.step_id] = {"meter_addr": "000000000033"}
    add_spec = specs["archive.add"]
    assert effective_params(add_spec, first, ctx)["meter_addr"] == "000000000011"
    assert effective_params(add_spec, second, ctx)["meter_addr"] == "000000000033"
    # run 级 --params 仍是最高层，但它是按块广播（两步同时变），不用于「只改一步」
    ctx.block_params["archive.add"] = {"meter_addr": "000000000000"}
    assert effective_params(add_spec, first, ctx)["meter_addr"] == "000000000000"
    assert effective_params(add_spec, second, ctx)["meter_addr"] == "000000000000"


# --------------------------------------------------------------------------- #
# 3. 执行（假能力 + 三块桩，无台架）：真读数值的判据
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_full_case_passes_and_reads_both_numbers(case_id: str, stub_non_meter_blocks) -> None:  # noqa: ANN001
    step_ids, refs, _block_order = structure(case_id)
    simcon, sent = fake_bench()
    result = run_case(case_id, simcon)

    assert result.verdict == "pass", result.to_dict()
    assert [record.step_id for record in result.blocks] == step_ids
    # 引用步的记录名 = 被引用零碎 id；内联绑表步 = 块 id
    ref_names = [record.block_id for record in result.blocks if record.sub_result is not None]
    assert ref_names == refs, (ref_names, refs)
    assert [record.block_id for record in result.blocks if record.sub_result is None] == (
        _block_order
    )
    assert [record.state for record in result.blocks] == [BLOCK_PASS] * len(step_ids)
    # 每个引用步都带完整子结果（REQS-0059：零碎单列 + 流程聚合两份都有）
    for record in result.blocks:
        if record.sub_result is not None:
            assert record.sub_title, record.step_id
            assert record.sub_result.verdict == "pass"
    # 表侧三步真的发了三帧不同的内嵌 645 请求（13H / 11H 电能 / 11H 电压）
    assert simcon.sent == [sent["addr"], sent["energy"], sent["voltage"]]
    assert simcon.sent[0] != simcon.sent[1] != simcon.sent[2]
    # 内联绑表 + 零碎③的读步都显式给了 expect_timeout → 块不再查 03H-F7
    assert simcon.timeout_queries == 0, (
        "绑表步与零碎③已显式钉 expect_timeout=15s，块不该再去查 03H-F7 取 t（实测 %d 次）"
        % simcon.timeout_queries
    )
    # 观测值进子结果（零碎③）：数值真值不比对，只报解出多少（观测 detail 优先）
    energy_read = result.blocks[-2].sub_result.blocks[-1]
    voltage_read = result.blocks[-1].sub_result.blocks[-1]
    assert "1234.56 kWh" in (energy_read.observation or energy_read).detail
    assert "220.1 V" in (voltage_read.observation or voltage_read).detail
    # 抄表子步带结构化观测，且四项判据字段齐全
    meter_obs = voltage_read.observation
    assert meter_obs is not None and meter_obs.complete
    for field in ("CS合法", "异常应答", "DI回显", "数值"):
        assert field in meter_obs.values, (field, meter_obs.values)


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_voltage_value_drift_still_passes_but_value_is_observed(case_id: str, stub_non_meter_blocks) -> None:  # noqa: ANN001
    """数值漂移不再判负（REQS-0044 §8.1 第4条）：219.2 V 是如实观测，步骤仍 pass。"""
    simcon, _sent = fake_bench(voltage_digits="2192")  # 219.2 V ≠ 220.1 V
    result = run_case(case_id, simcon)
    assert result.verdict == "pass", result.to_dict()
    voltage_ref = result.blocks[-1]
    assert voltage_ref.state == BLOCK_PASS, voltage_ref.detail
    read_rec = voltage_ref.sub_result.blocks[-1]
    assert read_rec.state == BLOCK_PASS, read_rec.detail
    assert read_rec.observation is not None
    assert read_rec.observation.values.get("数值") == 219.2, read_rec.observation.values


def test_explicit_expected_value_still_fails_on_mismatch(stub_non_meter_blocks) -> None:  # noqa: ANN001
    """显式给期望值才比对（0044 §8.1 第4条后半）：零碎③读步换成 eq 数值=220.1 仍判负。

    REQS-0059：判据单一事实源在零碎③，显式比对实验直接在零碎③上做。
    """
    import copy

    case = copy.deepcopy(load_case("meter_read_single"))
    read_step = case.plan[0]
    read_step.params["di"] = VOLTAGE_DI
    read_step.expect = [
        {"op": "complete"},
        {"op": "eq", "field": "数值", "value": 220.1},
    ]
    simcon, _sent = fake_bench(voltage_digits="2192")  # 219.2 V ≠ 220.1 V
    ctx = RunContext(
        run_id="run-explicit-frag",
        facts_ctx=FactsContext(probe=all_yes),
        block_specs=block_specs(),
        extras={"simcon": simcon},
    )
    result = execute_case(case, ctx)
    read_rec = result.blocks[-1]
    assert read_rec.state == BLOCK_FAIL, read_rec.detail
    assert "220.1" in read_rec.detail and "219.2" in read_rec.detail


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_voltage_di_echo_mismatch_is_fail(case_id: str, stub_non_meter_blocks) -> None:  # noqa: ANN001
    """请求 A 相电压却回了正向有功总电能（DI 回显不对）→ fail，不能当抄表成功。"""
    simcon, sent = fake_bench()
    simcon.replies[sent["voltage"]] = up_frame_with(
        read_reply_645(BENCH_ADDR, ENERGY_DI, "00123456")
    )
    result = run_case(case_id, simcon)
    voltage_ref = result.blocks[-1]
    assert voltage_ref.state == BLOCK_FAIL, voltage_ref.detail
    read_rec = voltage_ref.sub_result.blocks[-1]
    assert read_rec.observation is not None
    assert "未回显 DI" in read_rec.observation.detail and VOLTAGE_DI in read_rec.observation.detail


@pytest.mark.parametrize("case_id", [DAILY, FIRST_JOIN])
def test_on_fail_stop_skips_downstream_steps(case_id: str, stub_non_meter_blocks) -> None:  # noqa: ANN001
    """电能引用步失败后，电压引用步记 skipped 而不是照跑（on_fail=stop 连带跳过）。"""
    simcon, sent = fake_bench()
    # 电能步回「从站异常应答」（控制码 D6=1：0x91 | 0x40 = 0xD1）
    body = bytes([0x68]) + meter_addr_wire(BENCH_ADDR) + bytes([0x68, 0x91 | 0x40, 0x01, 0x33])
    exception_reply = (body + bytes([sum(body) & 0xFF, 0x16])).hex().upper()
    simcon.replies[sent["energy"]] = up_frame_with(exception_reply)
    result = run_case(case_id, simcon)
    energy_ref = result.blocks[-2]
    voltage_ref = result.blocks[-1]
    assert energy_ref.state == BLOCK_FAIL, energy_ref.detail
    read_rec = energy_ref.sub_result.blocks[-1]
    assert read_rec.observation is not None and read_rec.observation.values.get("异常应答") is True
    assert voltage_ref.state == BLOCK_SKIPPED, voltage_ref.detail
    # 跳过原因要点名「前序哪一步非 pass」+ 明说下游跳过
    assert energy_ref.step_id in voltage_ref.detail and "下游跳过" in voltage_ref.detail


def test_empty_data_unit_on_uplink_is_fail_with_reason() -> None:
    """真机「上行数据单元为空」（645 应答 L=0）时的现有口径：**fail**，原因点名未回显 DI。"""
    body = bytes([0x68]) + meter_addr_wire(BENCH_ADDR) + bytes([0x68, 0x91, 0x00])
    empty_reply = (body + bytes([sum(body) & 0xFF, 0x16])).hex().upper()
    verdict = judge_read_645(
        up_frame_with(empty_reply), expect_di=VOLTAGE_DI, expect_value=VOLTAGE_VALUE
    )
    assert verdict.state == BLOCK_FAIL, verdict.detail
    assert "未回显 DI" in verdict.detail
    assert verdict.block_state_of() == BLOCK_FAIL


# --------------------------------------------------------------------------- #
# 4. 645 帧里 DI 的字节序（锁死，防以后改错）
# --------------------------------------------------------------------------- #


def test_di_transport_order_is_locked() -> None:
    """DI 显示序 → 传输序 = **4 字节整体反序 + 逐字节 33H**。

    ``00010000`` → ``33 33 34 33``（台架实测帧里就是这个）
    ``02010100`` → ``33 34 34 35``
    """
    assert di_echo_hex(ENERGY_DI) == "33333433"
    assert di_echo_hex(VOLTAGE_DI) == "33343435"
    # 反向核对：解码器把传输序还原成显示序（parser_lib 645 适配器口径）
    assert di_echo_hex(VOLTAGE_DI) != VOLTAGE_DI, "传输序与显示序必须不同，否则没做换算"


def test_read_request_frames_lock_di_bytes_and_cs() -> None:
    """11H 读数据请求帧逐字节锁死（台架实测：地址域不反转、DI 传输序、CS 合法）。"""
    energy, err = build_645_read_frame(BENCH_ADDR, ENERGY_DI)
    voltage, err2 = build_645_read_frame(BENCH_ADDR, VOLTAGE_DI)
    assert (err, err2) == ("", "")
    assert energy == "68123456789012681104333334336816"
    assert voltage == "68123456789012681104333434356B16"  # DI 段 33 34 34 35
    assert voltage[20:28] == "33343435"
    for frame in (energy, voltage):
        raw = bytes.fromhex(frame)
        assert raw[0] == 0x68 and raw[7] == 0x68 and raw[-1] == 0x16
        assert raw[-2] == sum(raw[:-2]) % 256, "CS 必须是整帧除尾 2 字节求和低 8 位"


def test_expect_value_comparison_is_float_with_tolerance() -> None:
    """``expect_value`` 口径：float 比较 + 相对容差（1e-6），**不是字符串精确相等**。

    ``220.1`` 这种带小数的值不会因解析/浮点表示判错（220.10 / 220.1 都算一致），
    差 0.1 V 就必须判 fail。
    """
    for expect, ok in ((220.1, True), ("220.1", True), (220.10, True), (220.2, False),
                       (220, False)):
        verdict = judge_read_645(
            up_frame_with(read_reply_645(BENCH_ADDR, VOLTAGE_DI, "2201")),
            expect_di=VOLTAGE_DI,
            expect_value=expect,
        )
        assert (verdict.state == BLOCK_PASS) is ok, (expect, verdict.state, verdict.detail)
    assert judge_read_645(
        up_frame_with(read_reply_645(BENCH_ADDR, ENERGY_DI, "00123456")),
        expect_di=ENERGY_DI,
        expect_value=1234.56,
    ).state == BLOCK_PASS
