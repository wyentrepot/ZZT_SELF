"""场景名 → 用例组合（REQS-0046 需求点 1：一句话入口）。

要解决的问题
------------
实测（2026-12-03）：让 AI「测一条组网抄表用例」，它得先判断读哪个技能、确认台架在不在、
从 13 条标题都是「XX流程测试」的用例里挑一条、算出要不要复位/等多少秒/表地址用哪个、
补上 ``expect_sta_count``，然后才敢跑。7 组判断，任何一组漏了就跑歪。

本模块只做一件事：**把「人说的场景」翻成「确定的用例 id 列表 + 参数口径」**，
让调用方不必知道用例 id，也不必修参数。

口径（照 REQS 硬约束）
---------------------
- **只读**：本模块不跑用例、不连台架、不改任何状态；纯映射 + 校验。
- **不猜**：场景名认不出来就报错并列出可用场景，绝不「差不多就用那条」。
  选错用例会真的往台架上发帧（部分用例会复位 STA），猜的代价是毁台架状态。
- **不引入新判据**：场景只是用例组合 + 参数默认，判据仍归各自的 Step/Procedure。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

#: 场景定义：(场景 id, 中文别名[], 一句话用途, 用例 id 顺序, 参数口径, 备注)
#:
#: 用例顺序即执行顺序；``bench_ready`` 打头只做台架前置（开表口、确认会话在位），
#: 不计入产品通过率（kind=setup）。
SCENARIOS: Dict[str, Dict[str, Any]] = {
    "join_meter": {
        "aliases": ("组网抄表", "组网加抄表", "组网+抄表", "入网抄表", "组网并抄表"),
        "title": "组网抄表（台架前置 → 组网判定 → 绑表 → 抄表）",
        "case_ids": ["bench_ready", "nwk_join", "meter_daily"],
        "desc": (
            "一次把「STA 能不能入网」和「入网后能不能读到表」都判掉。"
            "nwk_join 判组网，meter_daily 判绑表与抄读（正向有功总电能 + A 相电压）。"
        ),
        "notes": "这两条都*不*复位，可以反复跑；要复位走 first_join。",
    },
    "first_join": {
        "aliases": ("首次组网", "首次入网", "换板组网", "上电组网"),
        "title": "首次组网（复位 STA → 建档 → 组网 → 绑表 → 抄表）",
        "case_ids": ["bench_ready", "meter_first_join"],
        "desc": "换板 / 台架重新上电后用这条：先复位 STA，再走完整的入网到抄表。",
        "notes": "会复位 STA，复位后链路恢复可能要几分钟（实测 62s~11min）。",
    },
    "daily": {
        "aliases": ("日常抄表", "抄表", "日常回归", "点抄"),
        "title": "日常抄表（不复位，链路已在网）",
        "case_ids": ["bench_ready", "meter_daily"],
        "desc": "台架已经在网时的最短验证：档案 → 查档 → 组网 → 绑表 → 抄电能 + 电压。",
        "notes": "不复位，典型 10 秒内出结论。",
    },
    "bench_only": {
        "aliases": ("台架自检", "台架就绪", "台架检查"),
        "title": "台架就绪自检（不开测，只确认设备口在位）",
        "case_ids": ["bench_ready"],
        "desc": "只确认模拟集中器 / 模拟电表会话在位、表口能应答，不做业务判定。",
        "notes": "排「是不是台架没起来」时先跑这条。",
    },
    # REQS-0061：分钟采集（安徽方案 1，CCO 召测）
    "mclt": {
        "aliases": ("分钟采集", "分钟采集回归", "分钟采集用例", "分钟级采集"),
        "title": "分钟采集（配任务挂档案 → 等 06H-F230 最终判据 → 删任务收尾）",
        "case_ids": ["mclt_collect_daily"],
        "desc": (
            "安徽方案 1 主流程：档案 → 组网 → 电表冻结数据注册 → 配任务 → 挂档案 → "
            "等 06H-F230 分钟采集上报（判任务号/表地址/协议/冻结时刻/内嵌 645 应答）→ "
            "删任务收尾。判据只看 1376.2 上报最终帧（用户拍板口径）。"
        ),
        "notes": (
            "不复位，典型 3 分钟内出结论（含等一个采集周期）；跑前要求台架为"
            "安徽分钟采集件（MCLT_ENABLE），电表冻结数据由用例内块幂等注册。"
        ),
    },
}

#: 场景 → 整轮超时建议（秒）：等待型用例多，默认 600s 不够时用这里的值。
SCENARIO_TIMEOUTS: Dict[str, float] = {
    "join_meter": 900.0,
    "first_join": 2400.0,
    "daily": 600.0,
    "bench_only": 120.0,
    "mclt": 600.0,
}


class UnknownScenario(LookupError):
    """场景名认不出来（**不猜**：选错用例会往台架上发帧）。"""

    def __init__(self, name: str, available: Sequence[str]):
        self.name = name
        self.available = list(available)
        super().__init__(
            "unknown_scenario: 没有这个场景 %r；可用场景：%s"
            % (name, "、".join(self.available) or "（无）")
        )


def _normalise(text: str) -> str:
    """场景名归一化：去空白、去常见分隔符、全角加号转半角、转小写。"""

    raw = str(text or "").strip().lower()
    for ch in (" ", "\t", "_", "-", "　"):
        raw = raw.replace(ch, "")
    return raw.replace("＋", "+")


def scenario_ids() -> List[str]:
    """全部场景 id（顺序稳定，供帮助文本 / 报错列可用项）。"""

    return list(SCENARIOS)


def resolve_scenario(name: str) -> Dict[str, Any]:
    """场景名（id 或中文别名）→ 场景定义；认不出来抛 :class:`UnknownScenario`。

    匹配顺序：场景 id 精确 → 别名精确 → 中文标题包含。**不做模糊猜**。
    """

    wanted = _normalise(name)
    if not wanted:
        raise UnknownScenario(name, scenario_ids())
    for sid in SCENARIOS:
        if _normalise(sid) == wanted:
            return dict(SCENARIOS[sid], id=sid)
    for sid, spec in SCENARIOS.items():
        for alias in spec.get("aliases") or ():
            if _normalise(alias) == wanted:
                return dict(spec, id=sid)
    # 允许「组网抄表用例」这类带后缀说法：别名是输入的子串才算命中
    for sid, spec in SCENARIOS.items():
        for alias in spec.get("aliases") or ():
            token = _normalise(alias)
            if token and token in wanted:
                return dict(spec, id=sid)
    raise UnknownScenario(name, scenario_ids())


def scenario_summary(name: str) -> Dict[str, Any]:
    """场景的一句话摘要（``wb case do`` 启动时先打给人看）。"""

    spec = resolve_scenario(name)
    return {
        "scenario": spec["id"],
        "title": spec.get("title") or "",
        "desc": spec.get("desc") or "",
        "notes": spec.get("notes") or "",
        "case_ids": list(spec.get("case_ids") or []),
        "timeout_s": SCENARIO_TIMEOUTS.get(spec["id"]),
    }


def scenario_case_ids(name: str) -> List[str]:
    """场景 → 用例 id 列表（执行顺序）；认不出来抛 :class:`UnknownScenario`。"""

    return list(resolve_scenario(name).get("case_ids") or [])


def describe_all() -> List[Dict[str, Any]]:
    """全部场景的摘要（帮助 / 自述用）。"""

    rows: List[Dict[str, Any]] = []
    for sid, spec in SCENARIOS.items():
        rows.append({
            "scenario": sid,
            "aliases": list(spec.get("aliases") or ()),
            "title": spec.get("title") or "",
            "case_ids": list(spec.get("case_ids") or []),
            "timeout_s": SCENARIO_TIMEOUTS.get(sid),
        })
    return rows


__all__ = [
    "SCENARIOS",
    "SCENARIO_TIMEOUTS",
    "UnknownScenario",
    "describe_all",
    "resolve_scenario",
    "scenario_case_ids",
    "scenario_ids",
    "scenario_summary",
]
