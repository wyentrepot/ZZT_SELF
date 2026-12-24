"""REQS-0059「用例引用用例」专项测试：门禁三规则、四态向上聚合、参数透传、报表零块名。

分层重构的核心机制集中在四处，这里逐处钉死：

1. **门禁三规则**（``blocks/loader.check_procedure_references``）：
   - 引用存在：``plan[].procedure`` 指向的用例必须已声明；
   - 循环引用：引用图出现环（含自引用）→ 拒绝；
   - 零碎先后边界：被引用用例声明了 ``requires_before`` 时，流程里**每个引用点**
     之前必须已引用过前置零碎；违反顺序直接拒绝，不做兜底补步
     （用户 2026-12-24 拍板：「组网一定要在档案下发后面才行」）。
2. **四态向上聚合**：引用步的块态 = 被引用用例四态 verdict 的折算
   （pass→pass / fail→fail / blocked→skipped / inconclusive→unknown），
   聚合规则一字不改——在流程层自动成立。
3. **参数透传**：引用层参数按名覆盖被引用用例内部步骤的既有键；
   陌生键不塞（防止把参数计算偷偷搬进引用层）；运行级覆盖仍是最优先。
4. **报表**：零碎动作词独立成表（块动作表必须保持纯块）、
   引用步失败原因 = 「<零碎名>：<子原因>」（业务语言，无块 id）。

无台架：不连 8790、不开串口；执行段用桩块 + 构造声明，零真实等待。
"""

from __future__ import annotations

import pytest

import case_runner.core.executor as executor
from case_runner.blocks import loader
from case_runner.core.executor import RunContext, execute_case
from case_runner.core.models import (
    BLOCK_FAIL,
    BLOCK_PASS,
    BLOCK_SKIPPED,
    BLOCK_UNKNOWN,
    CaseSpec,
    CaseStep,
)
from case_runner.core.planner import FactsContext
from case_runner.core.report import (
    BLOCK_ACTIONS,
    PROCEDURE_ACTIONS,
    action_label,
    classify_failure,
)

#: 门禁里「无参数计算」等静态规则由 test_cases_declaration 覆盖，这里不重复。


# --------------------------------------------------------------------------- #
# 素材：构造声明（不经 JSON 文件，聚焦机制本身）
# --------------------------------------------------------------------------- #


def _spec(case_id: str, plan: list[dict], *, requires_before: list[str] | None = None,
          needs: list[str] | None = None) -> CaseSpec:
    steps = [CaseStep(no=1, do="x", expect="y")]
    return CaseSpec(
        id=case_id,
        title=case_id,
        steps=steps,
        needs=needs or [],
        requires_before=requires_before or [],
        plan=plan,
    )


def _ref(step_id: str, target: str, params: dict | None = None) -> dict:
    step = {"id": step_id, "procedure": target, "params": params or {}}
    return step


# --------------------------------------------------------------------------- #
# 1. 门禁三规则（loader.check_procedure_references）
# --------------------------------------------------------------------------- #


def test_real_declarations_pass_reference_gate() -> None:
    """真实声明全量过门禁：既有五条流程 + 四个零碎的引用关系自洽。"""
    cases = loader.load_cases()
    problems = loader.check_procedure_references(cases)
    assert problems == [], "\n".join(problems)


def test_gate_rejects_unknown_case_ref() -> None:
    """规则 1：引用不存在的用例 → 拒绝，报出用例名与引用名。"""
    flow = _spec("flow", [_ref("r1", "no_such_fragment")])
    problems = loader.check_procedure_references([flow])
    assert any("no_such_fragment" in p for p in problems), problems


def test_gate_rejects_reference_cycle() -> None:
    """规则 2：引用图出现环 → 拒绝，报出完整环路径。"""
    a = _spec("cycle_a", [_ref("r1", "cycle_b")])
    b = _spec("cycle_b", [_ref("r1", "cycle_a")])
    problems = loader.check_procedure_references([a, b])
    assert any("循环" in p and "cycle_a" in p for p in problems), problems


def test_gate_rejects_self_reference() -> None:
    """规则 2（自引用）：引用自己也是环。"""
    a = _spec("self_ref", [_ref("r1", "self_ref")])
    problems = loader.check_procedure_references([a])
    assert any("循环" in p for p in problems), problems


def test_gate_rejects_requires_before_violation() -> None:
    """规则 3：引用②但①没在它之前被引用 → 拒绝，不做兜底补步。

    用户拍板口径：「组网一定要在档案下发后面才行」——引用顺序错 = 声明错，
    引擎不悄悄补步。
    """
    flow = _spec("flow_bad_order", [
        _ref("r2", "nwk_onnet"),      # ②在前，①还没引用
        _ref("r1", "archive_ready"),
    ])
    problems = loader.check_procedure_references([flow, *_real_ids_specs()])
    assert any("archive_ready" in p and "nwk_onnet" in p for p in problems), problems


def test_gate_accepts_correct_requires_before_order() -> None:
    """规则 3 正例：①在前、②在后 → 通过。"""
    flow = _spec("flow_ok_order", [
        _ref("r1", "archive_ready"),
        _ref("r2", "nwk_onnet"),
    ])
    problems = loader.check_procedure_references([flow, *_real_ids_specs()])
    assert problems == [], problems


def test_gate_checks_every_reference_point() -> None:
    """规则 3 逐引用点：同一零碎被引用两次，每个引用点都要满足前置。

    第一处引用满足边界，第二处引用之前若前置被「引用过」即满足——
    但把唯一满足边界的引用放到最后，前面的引用点必须被点名。
    """
    flow = _spec("flow_two_refs", [
        _ref("r3", "meter_read_single"),   # 点 1：前置②没引用过 → 违规
        _ref("r1", "archive_ready"),
        _ref("r2", "nwk_onnet"),
        _ref("r4", "meter_read_single"),   # 点 2：前置②已引用过 → 合规
    ])
    problems = loader.check_procedure_references([flow, *_real_ids_specs()])
    assert any("r3" in p and "meter_read_single" in p for p in problems), problems
    # 合规的引用点不误报
    assert not any("r4" in p for p in problems), problems


def _real_ids_specs() -> list[CaseSpec]:
    """把真实零碎声明带进门禁（requires_before 声明在真实零碎上）。"""
    wanted = {"archive_ready", "nwk_onnet", "meter_read_single"}
    return [case for case in loader.load_cases() if case.id in wanted]


# --------------------------------------------------------------------------- #
# 2. 四态向上聚合（执行器；桩块 + 构造声明，零台架）
# --------------------------------------------------------------------------- #


@pytest.fixture
def stub_blocks(monkeypatch: pytest.MonkeyPatch) -> dict:
    """桩块：``archive.add`` 直接 pass；``archive.query`` 回「在档=True」观测；
    ``param.init_01h_f2`` 回 unknown（说不清）。可按块记录收到的参数。"""
    from case_runner.core.expect import Observation

    captured: list[dict] = []

    def fake_get_block(block_id: str):
        def run(params, ctx=None):  # noqa: ANN001
            captured.append({"block": block_id, "params": dict(params)})
            if block_id == "archive.query":
                return executor.BlockResult(
                    state=BLOCK_UNKNOWN,
                    detail="桩：档案表含目标地址",
                    observation=Observation(
                        values={"在档": True},
                        complete=True,
                        reason_code="",
                        detail="桩：档案表含目标地址",
                    ),
                )
            if block_id == "param.init_01h_f2":
                return executor.BlockResult(state=BLOCK_UNKNOWN, detail="桩：说不清")
            return executor.BlockResult(state=BLOCK_PASS, detail="桩：pass")

        return run

    monkeypatch.setattr(executor, "get_block", fake_get_block)
    return captured


def _run(case: CaseSpec, specs: list[CaseSpec], *, probe=None) -> object:
    ctx = RunContext(
        run_id="run-%s" % case.id,
        facts_ctx=FactsContext(probe=probe or (lambda fact, params: "yes")),
        block_specs={spec.id: spec for spec in loader.load_blocks()},
        case_specs={spec.id: spec for spec in specs},
        extras={},
    )
    return execute_case(case, ctx)


FRAG_PASS = None
FRAG_FAIL = None
FRAG_UNKNOWN = None


def _frag_specs() -> list[CaseSpec]:
    """三个桩零碎：pass / fail（判据不成立）/ inconclusive（块说不清）。"""
    return [
        _spec("frag_pass", [{"id": "s1", "block": "archive.add", "params": {}}]),
        _spec("frag_fail", [{
            "id": "s1", "block": "archive.query",
            "expect": [{"op": "eq", "field": "在档", "value": False}],
        }]),
        _spec("frag_unknown", [{"id": "s1", "block": "param.init_01h_f2", "params": {}}]),
    ]


@pytest.mark.usefixtures("stub_blocks")
def test_ref_step_aggregates_pass_and_fail() -> None:
    """pass 零碎 → 引用步 pass；fail 零碎 → 引用步 fail，流程 verdict=fail。"""
    frags = _frag_specs()
    flow = _spec("flow_mix", [_ref("r1", "frag_pass"), _ref("r2", "frag_fail")])
    result = _run(flow, [flow, *frags])
    assert result.verdict == "fail", result.to_dict()
    assert result.blocks[0].state == BLOCK_PASS
    assert result.blocks[1].state == BLOCK_FAIL
    # 子结果完整带回（报表「零碎单列」的素材）
    assert result.blocks[0].sub_result.verdict == "pass"
    assert result.blocks[1].sub_result.verdict == "fail"
    assert result.blocks[1].sub_title == "frag_fail"


@pytest.mark.usefixtures("stub_blocks")
def test_ref_step_aggregates_unknown() -> None:
    """inconclusive 零碎 → 引用步 unknown，流程 verdict=inconclusive（说不清不冒充）。"""
    frags = _frag_specs()
    flow = _spec("flow_unk", [_ref("r1", "frag_unknown")])
    result = _run(flow, [flow, *frags])
    assert result.verdict == "inconclusive", result.to_dict()
    assert result.blocks[0].state == BLOCK_UNKNOWN


@pytest.mark.usefixtures("stub_blocks")
def test_ref_step_aggregates_blocked() -> None:
    """blocked 零碎（前置事实不满足，整条 skipped）→ 引用步 skipped，流程 verdict=blocked。"""
    frags = _frag_specs()
    flow = _spec("flow_blk", [_ref("r1", "frag_pass")])
    result = _run(
        flow,
        [flow, *frags],
        probe=lambda fact, params: "no",  # 台架不具备：任何前置事实都探测失败
    )
    assert result.verdict == "blocked", result.to_dict()
    assert result.blocks[0].state == BLOCK_SKIPPED


@pytest.mark.usefixtures("stub_blocks")
def test_ref_depth_guard_stops_recursion() -> None:
    """引用嵌套超过运行期上限 → 深处记 skipped 并点名「嵌套超过上限」，流程 verdict=blocked。"""
    chain = [_spec("chain_00", [_ref("r1", "chain_01")])]
    for i in range(1, 12):
        chain.append(_spec("chain_%02d" % i, [_ref("r1", "chain_%02d" % (i + 1))]))
    result = _run(chain[0], chain)
    assert result.verdict == "blocked", result.to_dict()

    def _deepest(rec):
        if rec.sub_result is None:
            return rec
        return _deepest(rec.sub_result.blocks[-1])

    deepest = _deepest(result.blocks[0])
    assert "嵌套超过上限" in deepest.detail, deepest.detail


# --------------------------------------------------------------------------- #
# 3. 参数透传（按名覆盖既有键；陌生键不塞；运行级覆盖最优先）
# --------------------------------------------------------------------------- #


@pytest.mark.usefixtures("stub_blocks")
def test_ref_params_override_by_name_only(stub_blocks) -> None:
    """引用层参数只覆盖被引用用例内部已存在的键；陌生键不塞进块参数。"""
    frags = [
        _spec("frag_cap", [{"id": "s1", "block": "archive.add", "params": {"di": "00010000"}}]),
    ]
    flow = _spec("flow_cap", [_ref(
        "r1", "frag_cap", params={"di": "02010100", "陌生键": "不许进来"}
    )])
    _run(flow, [flow, *frags])
    assert stub_blocks, "桩块没有被调用"
    received = stub_blocks[-1]["params"]
    assert received.get("di") == "02010100", received
    assert "陌生键" not in received, received


@pytest.mark.usefixtures("stub_blocks")
def test_ref_params_do_not_leak_between_refs(stub_blocks) -> None:
    """同一零碎被引用两次、各带不同参数：后一次不覆盖前一次的块参数。"""
    frags = [
        _spec("frag_cap", [{"id": "s1", "block": "archive.add", "params": {"di": "00010000"}}]),
    ]
    flow = _spec("flow_two", [
        _ref("r1", "frag_cap", params={"di": "02010100"}),
        _ref("r2", "frag_cap", params={}),
    ])
    _run(flow, [flow, *frags])
    dis = [entry["params"].get("di") for entry in stub_blocks]
    assert dis == ["02010100", "00010000"], dis


@pytest.mark.usefixtures("stub_blocks")
def test_run_level_params_still_highest_priority(stub_blocks) -> None:
    """优先级：引用层 < 运行级按块覆盖（ctx.block_params 仍是最高层）。"""
    frags = [
        _spec("frag_cap", [{"id": "s1", "block": "archive.add", "params": {"di": "00010000"}}]),
    ]
    flow = _spec("flow_prio", [_ref("r1", "frag_cap", params={"di": "02010100"})])
    ctx = RunContext(
        run_id="run-prio",
        facts_ctx=FactsContext(probe=lambda fact, params: "yes"),
        block_specs={spec.id: spec for spec in loader.load_blocks()},
        case_specs={spec.id: spec for spec in [flow, *frags]},
        block_params={"archive.add": {"di": "999999999999"}},
        extras={},
    )
    execute_case(flow, ctx)
    assert stub_blocks[-1]["params"].get("di") == "999999999999"


# --------------------------------------------------------------------------- #
# 4. 报表：零碎动作词独立成表、引用步失败原因 = 零碎名 + 子原因
# --------------------------------------------------------------------------- #


def test_procedure_action_table_is_disjoint_from_block_table() -> None:
    """零碎动作表与块动作表键不相交：块动作表必须保持纯块（有测试钉死 23 块）。"""
    overlap = set(PROCEDURE_ACTIONS) & set(BLOCK_ACTIONS)
    assert overlap == set(), sorted(overlap)


def test_every_referenced_fragment_has_action_label() -> None:
    """被流程引用的零碎用例都必须有业务动作词（报表不出现块 id / 用例 id）。"""
    referenced: set[str] = set()
    for case in loader.load_cases():
        referenced.update(case.procedure_refs())
    for case_id in sorted(referenced):
        assert action_label(case_id), "零碎 %r 缺业务动作词（PROCEDURE_ACTIONS）" % case_id


def test_block_action_label_still_from_block_table() -> None:
    """块 id 的动作词仍出自块表，零碎表不做兜底。"""
    assert action_label("meter.read_645") == BLOCK_ACTIONS["meter.read_645"]


def test_classify_failure_uses_sub_case_summary() -> None:
    """引用步失败原因 = 「<零碎名>：<子原因>」，业务语言、不带块 id。"""
    sub = {
        "title": "单表抄读",
        "verdict": "fail",
        "blocks": [{
            "block_id": "meter.read_645", "state": "fail",
            "detail": "判据不成立：数值 无值",
        }],
    }
    record = {
        "block_id": "meter_read_single", "state": "fail", "detail": "单表抄读：判据不成立",
        "sub_case": sub,
    }
    phrase = classify_failure(record)
    assert phrase.startswith("单表抄读："), phrase
    assert "meter.read_645" not in phrase and "meter_read_single" not in phrase, phrase


def test_classify_failure_prefixes_bench_and_unclear_for_sub_case() -> None:
    """子摘要自带「台架不具备：/说不清：」前缀时摘掉，由本层按本步状态统一加前缀。"""
    sub_blocked = {
        "title": "单表组网", "verdict": "blocked",
        "blocks": [{"block_id": "nwk.topology", "state": "skipped", "detail": "台架不具备：无应答"}],
    }
    phrase = classify_failure({
        "block_id": "nwk_onnet", "state": BLOCK_SKIPPED, "detail": "",
        "sub_case": sub_blocked,
    })
    assert phrase.startswith("台架不具备：单表组网："), phrase

    sub_unclear = {
        "title": "单表抄读", "verdict": "inconclusive",
        "blocks": [{"block_id": "meter.read_645", "state": BLOCK_UNKNOWN, "detail": "等满无应答"}],
    }
    phrase = classify_failure({
        "block_id": "meter_read_single", "state": BLOCK_UNKNOWN, "detail": "",
        "sub_case": sub_unclear,
    })
    assert phrase.startswith("说不清：单表抄读："), phrase
    assert "说不清：说不清" not in phrase, phrase
