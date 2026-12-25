"""分钟采集（MCLT）原子块 —— REQS-0061 真机走查定口径（2026-12-25 实测）。

链路（安徽方案 1，CCO 召测）：主站 11H-F231 配任务 → 11H-F232 关联档案 →
CCO 0x00E2 下发 STA → STA 周期读表 → 0x00E4 主动上报 → CCO 组 06H-F230 上送。
用例口径（用户拍板）：**只看最终结果 06H-F230**；0x00E2/0x00E4 载波中间帧
不进判据，留作排查证据。

实测定下的三个口径（都是踩坑换来的，块内固化，用例不用记）：

1. **档案地址换算**：11H-F232 的表地址用 :func:`common.archive_addr_of`
   （CCO 存储序）——关联处理会把 STA 地址整字节反序再查设备表，645 线上序
   永远查不到（STA MAC 非回文时；回文 MAC 两种序同值所以历史上没暴露）。
2. **数据项 = 645 传输序**：11H-F231 的数据项标识 STA 拿到后**原样当 645
   线上 DI** 用（DI0 在前）；用例声明 645 显示序（如电压 ``02010100``），
   本层负责反序成传输序（``00010102``）。安徽卡原文示例按显示序写字节，
   与实机行为冲突，以实机为准（差异已记录 REQS-0061）。
3. **电表冻结数据前置**：模拟电表寄存器表默认只有 ``00010000``，电压/电流
   DI 不注册则 STA 读表全回否认 → 永远组不出上报。``mclt.meter_frozen_prepare``
   开跑前幂等注册。

帧布局口径（CCO 实测，1376.2 本地面）：``68 L_lo L_hi C R(5) seq AFN DT(2)
appdata… CS 16``，L=整帧长度；应用数据 = 第 13 字节起至 CS 前。
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Tuple

from case_runner.blocks.common import (
    archive_addr_of,
    block_action_params,
    call_verify,
    capability_gate,
    int_of,
    normalize_addr,
    require_target,
    resolve_simcon,
    send_step,
    steps_of,
    verify_failure_state,
)
from case_runner.core.expect import (
    OBS_BENCH_UNREACHABLE,
    OBS_INCOMPLETE,
    OBS_INVALID_PARAM,
    OBS_TIMEOUT,
    Observation,
)
from case_runner.core.executor import BlockResult
from case_runner.core.models import BLOCK_FAIL, BLOCK_PASS, BLOCK_SKIPPED, BLOCK_UNKNOWN
from case_runner.core.registry import register_block

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

BLOCK_PREPARE = "mclt.meter_frozen_prepare"
BLOCK_TASK_CONFIG = "mclt.task_config"
BLOCK_TASK_ARCHIVE = "mclt.task_archive"
BLOCK_TASK_QUERY = "mclt.task_query"
BLOCK_TASK_DELETE = "mclt.task_delete"
BLOCK_WAIT_REPORT = "mclt.wait_report"

AFN_ROUTE_SET = 0x11      # 11H：路由设置（F231 任务配置 / F232 关联档案）
AFN_ROUTE_QUERY = 0x10    # 10H：路由查询（F230 任务数量+位图 / F2 从节点信息）
AFN_REPORT = 0x06         # 06H：主动上报（F230 分钟采集数据）
FN_TASK_CFG = 231
FN_TASK_METER = 232
FN_TASK_BITMAP = 230
FN_MCLT_REPORT = 230
FN_NODE_INFO = 2          # 10H-F2：从节点信息（在网性核对用）

#: 数据单元标识 DT 字段（CCO 实测帧，1376.2 本地面固定值）
_DT_TASK_CFG = (0x40, 0x1C)
_DT_TASK_METER = (0x80, 0x1C)
_DT_TASK_BITMAP = (0x20, 0x1C)
_DT_NODE_INFO = (0x02, 0x00)

#: 10H-F2 条目属性的「在网」位（REQS-0061 台架实测两轮：在网条目首字节 D1/F1
#: ——bit7 恒 1、bit5 随运行态波动；仅档案/离线条目 = 0F（bit7=0）。判据只取
#: bit7，不锁全字节。若口径失效表现为主流程误 FAIL（可见），比静默假通过好）。
_ATTR_ONLINE_BIT = 0x80

#: 模拟电表冻结数据默认注册项（显示序 DI → 电表脑值；小数位随值）
DEFAULT_FROZEN_ITEMS = [
    {"di": "02010100", "value": "220.3"},   # A 相电压
    {"di": "02020100", "value": "1.425"},   # A 相电流
]

#: 等上报单步超时上限：simcon 服务端 verify 任务 240s 硬闸，留余量
WAIT_REPORT_MAX_S = 180.0


# --------------------------------------------------------------------------- #
# 帧应用数据解析（CCO 本地面固定布局）
# --------------------------------------------------------------------------- #

def _hex_bytes_of(matched: Any) -> bytes:
    """matched 帧文本（``68 14 00 83 …`` 空格分隔或连续 hex）→ bytes；失败空串。"""
    text = str(matched or "").strip()
    if not text:
        return b""
    raw = text.replace(" ", "").replace("\n", "")
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return b""


def _app_data_of(frame: bytes, afn: int, dt: Tuple[int, int]) -> bytes:
    """按本地帧布局取应用数据段：AFN 固定在第 10 字节，DT 两位，CS 前止。"""
    if len(frame) < 16 or frame[0] != 0x68 or frame[10] != afn:
        return b""
    if tuple(frame[11:13]) != tuple(dt):
        return b""
    total = frame[1] | (frame[2] << 8)
    if total <= 13 or total > len(frame):
        total = len(frame)
    end = total - 2 if total <= len(frame) else len(frame) - 2
    return frame[13:end]


def _task_cfg_echo_fields(app: bytes) -> Optional[Mapping[str, Any]]:
    """11H-F231 回显应用数据：任务号/启用标志/协议/周期/结果（CCO 固定 5 字节）。"""
    if len(app) < 5:
        return None
    return {"task_no": app[0], "action": app[1], "protocol": app[2],
            "cycle_min": app[3], "result": app[4]}


def _task_meter_echo_fields(app: bytes) -> Optional[Mapping[str, Any]]:
    """11H-F232 回显应用数据：任务号/结果（CCO 固定 2 字节）。"""
    if len(app) < 2:
        return None
    return {"task_no": app[0], "result": app[1]}


def _task_bitmap_fields(app: bytes) -> Optional[Mapping[str, Any]]:
    """10H-F230 应答应用数据：任务总数(1B) + 32bit 位图(小端 4B)。"""
    if len(app) < 5:
        return None
    total = app[0]
    bitmap = int.from_bytes(app[1:5], "little")
    present = [n for n in range(1, 16) if bitmap & (1 << n)]
    return {"total": total, "bitmap": bitmap, "present": present}


def _mclt_report_fields(app: bytes) -> Optional[Mapping[str, Any]]:
    """06H-F230 应用数据（真机 2026-12-25 实测帧定版）：
    任务号(1B)+表地址(6B)+协议(1B)+采集时间(6B BCD 秒分时日月年，起点=第 8 字节，
    实测 10:31:00 整分冻结点)+数据总长(2B 小端)+内嵌 645 应答帧。"""
    if len(app) < 16:
        return None
    task_no = app[0]
    addr_hex = app[1:7].hex()          # 645 线序 = 电表人读地址（正序原样）
    protocol = app[7]
    freeze_bcd = app[8:14]
    try:
        freeze = "%02d:%02d:%02d %02d-%02d-%02d" % tuple(
            int("%02x" % b) for b in freeze_bcd)  # 秒 分 时 日 月 年
    except ValueError:
        freeze = freeze_bcd.hex()
    # 内嵌 645 应答帧计数（68 … 16 成对扫；帧尾 16 之前都算）
    embedded = 0
    i = 16
    while True:
        start = app.find(0x68.to_bytes(1, "big"), i)
        if start < 0:
            break
        end = app.find(0x16.to_bytes(1, "big"), start + 8)
        if end < 0:
            break
        embedded += 1
        i = end + 1
    return {"task_no": task_no, "addr": addr_hex, "protocol": protocol,
            "freeze_time": freeze, "embedded_645": embedded}


# --------------------------------------------------------------------------- #
# 共用小件
# --------------------------------------------------------------------------- #

def _env_skip(detail: str) -> BlockResult:
    return BlockResult(state=BLOCK_SKIPPED,
                       observation=Observation(values={}, complete=False,
                                               reason_code=OBS_BENCH_UNREACHABLE,
                                               detail=detail),
                       detail=detail)


def _gate_or_skip(cap: Any, injected: bool, block_id: str) -> Optional[BlockResult]:
    gate = capability_gate(cap, injected)
    if gate is None:
        return None
    detail = "%s 能力不就绪，块未执行（不是设备结论）：%s" % (
        block_id, getattr(gate, "detail", "") or "")
    return _env_skip(detail)


def _no_reply(result: Mapping[str, Any], block_id: str, label: str,
              job_ids: List[str]) -> BlockResult:
    state, why = verify_failure_state(result)
    if state == BLOCK_SKIPPED:
        return _env_skip("%s：%s" % (block_id, why))
    code = OBS_TIMEOUT if state == BLOCK_UNKNOWN and "超时" in why else OBS_INCOMPLETE
    detail = "%s：%s帧未得到可判定应答（%s）" % (block_id, label, why)
    return BlockResult(state=BLOCK_UNKNOWN,
                       observation=Observation(values={}, complete=False,
                                               reason_code=code, detail=detail),
                       detail=detail, evidence_ids=job_ids)


def _single_step(cap: Any, name: str, afn: int, fn: int, params: Mapping[str, Any],
                 expect_afn: int, expect_fn: int, timeout: float,
                 job_ids: List[str]) -> Optional[List[Mapping[str, Any]]]:
    """发一跳语义步骤并取步骤结果；不可判定时填 _no_reply 由调用方返回。"""
    result = call_verify(cap, [send_step(name, afn, fn, params,
                                         expect_afn=expect_afn,
                                         expect_fn=expect_fn, timeout=timeout)])
    if result.get("job_id"):
        job_ids.append(str(result["job_id"]))
    steps = steps_of(result)
    if not steps:
        raise _VerifyUndetermined(result)
    return steps


class _VerifyUndetermined(Exception):
    """verify 结果不可判定（未发出/超时/环境），携带原始结果供归一。"""

    def __init__(self, result: Mapping[str, Any]) -> None:
        super().__init__(str(result.get("error") or result.get("detail") or "verify 不可判定"))
        self.result = result


# --------------------------------------------------------------------------- #
# ① mclt.meter_frozen_prepare —— 电表冻结数据 DI 幂等注册
# --------------------------------------------------------------------------- #

def block_meter_frozen_prepare(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.meter_frozen_prepare``：给模拟电表注册分钟冻结数据项（幂等）。

    观测：``数据项``（显示序 DI 列表）/ ``写入``（逐项 set_ok / 失败原因）。
    判据由步骤 expect 判（``eq 写入=全部成功``）；失败即环境/配置问题。
    """
    action = block_action_params(params)
    raw_items = action.get("items") or DEFAULT_FROZEN_ITEMS
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return _invalid("%s 参数 items 应为列表" % BLOCK_PREPARE)
    items: List[Mapping[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, Mapping):
            return _invalid("%s 参数 items[] 应为对象 {di, value}" % BLOCK_PREPARE)
        di = _di_hex_of(it.get("di"))
        if not di:  # 数据标识 4B = 8 位 hex（显示序）
            return _invalid("%s 数据标识应为 4 字节显示序 hex（如 02010100），收到 %r"
                            % (BLOCK_PREPARE, it.get("di")))
        value = str(it.get("value", "")).strip()
        if not value:
            return _invalid("%s 数据项 %s 缺 value" % (BLOCK_PREPARE, di))
        items.append({"di": di, "value": value})

    cap, injected = _simeter_cap(ctx)
    if cap is None:
        return _env_skip("%s：模拟电表能力不可用（WORKBENCH_BASE 未配置且未注入）" % BLOCK_PREPARE)
    gate = capability_gate(cap, injected, label="simeter")
    if gate is not None:
        return _env_skip("%s 能力不就绪，块未执行：%s" % (
            BLOCK_PREPARE, getattr(gate, "detail", "") or ""))

    values: dict[str, Any] = {"数据项": [it["di"] for it in items]}
    failed: List[str] = []
    for it in items:
        out = cap.data_set(di=it["di"], value=it["value"])
        if not out.get("ok"):
            failed.append("%s：%s" % (it["di"], out.get("error") or out.get("detail")))
        else:
            values.setdefault("写入", []).append(
                {"di": it["di"], "value": it["value"]})
    if failed:
        values["写入"] = values.get("写入", [])
        values["失败"] = failed
        detail = "%s：数据项注册未全部成功（%s）——STA 读冻结数据会拿空，" \
                 "上报出不来（这是台架配置问题，不是链路结论）" % (BLOCK_PREPARE, "；".join(failed))
        return BlockResult(state=BLOCK_UNKNOWN,
                           observation=Observation(values=values, complete=False,
                                                   reason_code=OBS_BENCH_UNREACHABLE,
                                                   detail=detail),
                           detail=detail)
    detail = "%s：冻结数据项已注册（%s），STA 周期读表才有数可报" % (
        BLOCK_PREPARE, "、".join("%s=%s" % (it["di"], it["value"]) for it in items))
    return BlockResult(state=BLOCK_PASS,
                       observation=Observation(values=values, complete=True, detail=detail),
                       detail=detail)


def _invalid(detail: str) -> BlockResult:
    return BlockResult(state=BLOCK_UNKNOWN,
                       observation=Observation(values={}, complete=False,
                                               reason_code=OBS_INVALID_PARAM,
                                               detail=detail),
                       detail=detail)


def _simeter_cap(ctx: Any = None) -> Tuple[Any, bool]:
    """取模拟电表能力；未注入且无环境变量 → (None, False)。"""
    from case_runner.blocks.common import extras_of
    extras = extras_of(ctx)
    candidates = [extras.get(key) for key in ("simeter", "simeter_cap")]
    bundle = extras.get("capabilities")
    if isinstance(bundle, Mapping):
        candidates.append(bundle.get("simeter"))
    for candidate in candidates:
        if candidate is not None and hasattr(candidate, "data_set"):
            return candidate, True
    from case_runner.capabilities.simeter import SimeterCapability, ENV_BASE_URL
    import os
    base = os.environ.get(ENV_BASE_URL, "").strip()
    if not base:
        return None, False
    return SimeterCapability(base_url=base), False


# --------------------------------------------------------------------------- #
# ② mclt.task_config —— 11H-F231 任务配置（数据项显示序入参，块内转传输序）
# --------------------------------------------------------------------------- #

def _di_hex_of(value: Any) -> str:
    """数据标识入参 → 4 字节显示序 hex（``02010100``）；非法返回 ``""``。

    注意不能用 :func:`common.normalize_addr`——那是 12 位 BCD 表地址口径，
    8 位 hex 数据标识会被它整段拒掉。
    """
    text = str(value or "").strip().replace(" ", "")
    if len(text) != 8:
        return ""
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return ""
    return raw.hex()


def _wire_di_of(display_di: str) -> str:
    """645 显示序 DI（``02010100``）→ 传输序（``00010102``，STA 原样当线上 DI）。"""
    return bytes.fromhex(display_di)[::-1].hex()


def block_task_config(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.task_config``：11H-F231 下发采集任务，判据 = 回显结果码 0。

    入参：``task_no``（1-15）/ ``protocol``（2=645 / 3=698）/ ``cycle_min``（1-60）/
    ``items``（``[{"di": 显示序, "reply_len": n}, …]``，di 缺省电压+电流）。
    观测：``任务号`` / ``周期`` / ``协议`` / ``配置结果``（``成功`` / ``拒绝:<结果码>``）。
    """
    target, error = require_target(params, AFN_ROUTE_SET, FN_TASK_CFG, BLOCK_TASK_CONFIG)
    if target is None:
        return _invalid(error)
    action = block_action_params(params)
    task_no = int_of(action.get("task_no", 1))
    if task_no is None or not 1 <= task_no <= 15:
        return _invalid("%s 参数 task_no 应为 1-15，收到 %r" % (BLOCK_TASK_CONFIG, action.get("task_no")))
    protocol = int_of(action.get("protocol", 2))
    if protocol not in (2, 3):
        return _invalid("%s 参数 protocol 只能是 2（645）或 3（698），收到 %r"
                        % (BLOCK_TASK_CONFIG, action.get("protocol")))
    cycle_min = int_of(action.get("cycle_min", 1))
    if cycle_min is None or not 1 <= cycle_min <= 60:
        return _invalid("%s 参数 cycle_min 应为 1-60，收到 %r" % (BLOCK_TASK_CONFIG, action.get("cycle_min")))

    raw_items = action.get("items")
    if raw_items is None:
        raw_items = [{"di": "02010100", "reply_len": 4},
                     {"di": "02020100", "reply_len": 4}]
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)) or not raw_items:
        return _invalid("%s 参数 items 应为非空列表" % BLOCK_TASK_CONFIG)
    wire_items: List[dict] = []
    for it in raw_items:
        if not isinstance(it, Mapping):
            return _invalid("%s 参数 items[] 应为对象" % BLOCK_TASK_CONFIG)
        di = _di_hex_of(it.get("di"))
        if not di:
            return _invalid("%s 数据标识应为 4 字节显示序 hex（如 02010100），收到 %r"
                            % (BLOCK_TASK_CONFIG, it.get("di")))
        reply_len = int_of(it.get("reply_len", 4))
        if reply_len is None or not 1 <= reply_len <= 200:
            return _invalid("%s reply_len 应为 1-200，收到 %r" % (BLOCK_TASK_CONFIG, it.get("reply_len")))
        wire_items.append({"meter_type": int(it.get("meter_type", 0)),
                           "item": _wire_di_of(di), "reply_len": reply_len})

    cap, injected = resolve_simcon(ctx)
    skip = _gate_or_skip(cap, injected, BLOCK_TASK_CONFIG)
    if skip is not None:
        return skip

    send_params = {"task_no": task_no, "action": "enable",
                   "protocol": protocol, "cycle_min": cycle_min,
                   "items": wire_items}
    job_ids: List[str] = []
    try:
        steps = _single_step(cap, "配置分钟采集任务 %d（%d 分钟/协议 %d）" % (task_no, cycle_min, protocol),
                             AFN_ROUTE_SET, FN_TASK_CFG, send_params,
                             AFN_ROUTE_SET, FN_TASK_CFG, 15.0, job_ids)
    except _VerifyUndetermined as exc:
        return _no_reply(exc.result, BLOCK_TASK_CONFIG, "11H-F231 ", job_ids)
    step = steps[-1]
    fields = _task_cfg_echo_fields(_app_data_of(_hex_bytes_of(step.get("matched")),
                                                 AFN_ROUTE_SET, _DT_TASK_CFG))
    if fields is None:
        detail = "%s：回显帧拿不到结果字段（matched=%s）" % (BLOCK_TASK_CONFIG, step.get("matched"))
        return BlockResult(state=BLOCK_UNKNOWN,
                           observation=Observation(values={}, complete=False,
                                                   reason_code=OBS_INCOMPLETE, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    if fields.get("task_no") != task_no:
        detail = "%s：回显任务号 %s 与下发 %d 不一致（防串任务）" % (
            BLOCK_TASK_CONFIG, fields.get("task_no"), task_no)
        return BlockResult(state=BLOCK_FAIL,
                           observation=Observation(
                               values={"任务号": fields.get("task_no"),
                                       "配置结果": "任务号不匹配"},
                               complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    if fields.get("result") == 0:
        detail = "%s：任务 %d 配置成功（周期 %d 分钟/协议 %d，回显结果码 0）" % (
            BLOCK_TASK_CONFIG, task_no, cycle_min, protocol)
        values = {"任务号": task_no, "周期": cycle_min, "协议": protocol, "配置结果": "成功"}
        return BlockResult(state=BLOCK_PASS,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    detail = "%s：CCO 回显结果码 %d（0=成功 1=任务不存在 2=重复 3=协议未知 4=参数/数量越界）" % (
        BLOCK_TASK_CONFIG, fields.get("result"))
    return BlockResult(state=BLOCK_FAIL,
                       observation=Observation(
                           values={"任务号": task_no, "周期": cycle_min,
                                   "配置结果": "拒绝:<%s>" % fields.get("result")},
                           complete=True, detail=detail),
                       detail=detail, evidence_ids=job_ids)


# --------------------------------------------------------------------------- #
# ③ mclt.task_archive —— 11H-F232 关联档案（地址换算固化为 CCO 存储序）
# --------------------------------------------------------------------------- #

def _node_online_state(app: bytes, wire_hex: str) -> Optional[bool]:
    """10H-F2 应用数据里按下发字节找条目，判在网性。

    条目 = 地址 6B + 属性 2B；属性首字节 == :data:`_ATTR_ONLINE_FIRST` 判在网。
    找不到条目 → ``None``（关联可能没落地）。地址按 6 字节原样匹配，不会撞
    反序形态（两者字节串不同；回文地址只有一条、判在同一条上）。
    """
    pattern = bytes.fromhex(wire_hex)
    i = app.find(pattern)
    if i < 0 or i + 8 > len(app):
        return None
    return bool(app[i + 6] & _ATTR_ONLINE_BIT)


def block_task_archive(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.task_archive``：11H-F232 把表地址挂到采集任务，判据 = 回显结果码 0。

    入参：``task_no`` / ``meter_addr``（电表 645 人读地址，块内 archive_addr_of
    换算成 CCO 存储序——**实测口径**：关联处理把 STA 地址整字节反序查设备表）。
    观测：``任务号`` / ``档案地址`` / ``关联结果``。
    """
    target, error = require_target(params, AFN_ROUTE_SET, FN_TASK_METER, BLOCK_TASK_ARCHIVE)
    if target is None:
        return _invalid(error)
    action = block_action_params(params)
    task_no = int_of(action.get("task_no"))
    if task_no is None or not 1 <= task_no <= 15:
        return _invalid("%s 参数 task_no 应为 1-15，收到 %r" % (BLOCK_TASK_ARCHIVE, action.get("task_no")))
    meter_addr = normalize_addr(action.get("meter_addr"))
    if not meter_addr:
        from case_runner.core.defaults import default_meter_addr
        meter_addr = normalize_addr(default_meter_addr())
    if not meter_addr:
        return _invalid("%s 缺少必填参数 meter_addr（12 位 645 人读地址）" % BLOCK_TASK_ARCHIVE)
    archive_addr = archive_addr_of(meter_addr)
    if not archive_addr:
        return _invalid("%s 表地址 %s 换算失败" % (BLOCK_TASK_ARCHIVE, meter_addr))

    cap, injected = resolve_simcon(ctx)
    skip = _gate_or_skip(cap, injected, BLOCK_TASK_ARCHIVE)
    if skip is not None:
        return skip

    job_ids: List[str] = []
    try:
        steps = _single_step(cap, "关联档案 %s → 任务 %d" % (archive_addr, task_no),
                             AFN_ROUTE_SET, FN_TASK_METER,
                             {"task_no": task_no, "meters": [archive_addr]},
                             AFN_ROUTE_SET, FN_TASK_METER, 15.0, job_ids)
    except _VerifyUndetermined as exc:
        return _no_reply(exc.result, BLOCK_TASK_ARCHIVE, "11H-F232 ", job_ids)
    step = steps[-1]
    fields = _task_meter_echo_fields(_app_data_of(_hex_bytes_of(step.get("matched")),
                                                   AFN_ROUTE_SET, _DT_TASK_METER))
    if fields is None:
        detail = "%s：回显帧拿不到结果字段（matched=%s）" % (BLOCK_TASK_ARCHIVE, step.get("matched"))
        return BlockResult(state=BLOCK_UNKNOWN,
                           observation=Observation(values={}, complete=False,
                                                   reason_code=OBS_INCOMPLETE, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    values = {"任务号": fields.get("task_no"), "表地址": meter_addr,
              "上线字节序": "人读直排（%s，编码入参 %s）" % (
                  bytes.fromhex(meter_addr).hex(" "), archive_addr)}
    if fields.get("result") == 0 and fields.get("task_no") == task_no:
        # 在网判据（盲测缺口根拦，REQS-0061）：F232 回 0 只代表指令被接受，
        # 关联可能挂到设备表里的离线条目（地址方向错/脏档案条目都是这个表现）。
        # 查 10H-F2 按下发的线上字节找条目，属性非「关联生成」形态即 FAIL。
        try:
            qsteps = _single_step(cap, "设备表核对在网性（%s）" % meter_addr,
                                  AFN_ROUTE_QUERY, FN_NODE_INFO,
                                  {"start": 0, "count": 16},
                                  AFN_ROUTE_QUERY, FN_NODE_INFO, 15.0, job_ids)
        except _VerifyUndetermined as exc:
            detail = ("%s：关联回显结果码 0，但设备表核对不可判定（%s）——"
                      "不当作成功（宁可拦下，不收空确认）") % (BLOCK_TASK_ARCHIVE, exc)
            values["关联结果"] = "成功但在网未定"
            return BlockResult(state=BLOCK_UNKNOWN,
                               observation=Observation(values=values, complete=False,
                                                       reason_code=OBS_INCOMPLETE,
                                                       detail=detail),
                               detail=detail, evidence_ids=job_ids)
        qstep = qsteps[-1]
        online = _node_online_state(
            _app_data_of(_hex_bytes_of(qstep.get("matched")),
                         AFN_ROUTE_QUERY, _DT_NODE_INFO),
            meter_addr)
        if online is True:
            detail = ("%s：档案 %s 已挂到任务 %d 且设备在网（回显结果码 0 + "
                      "设备表在网属性命中；表地址 %s）") % (
                BLOCK_TASK_ARCHIVE, archive_addr, task_no, meter_addr)
            values["关联结果"] = "成功（在网）"
            return BlockResult(state=BLOCK_PASS,
                               observation=Observation(values=values, complete=True,
                                                       detail=detail),
                               detail=detail, evidence_ids=job_ids)
        values["关联结果"] = "成功但设备不在网" if online is False else "成功但条目未找到"
        detail = ("%s：F232 回 0 但按线上的表地址 %s 在设备表里%s——"
                  "典型的地址方向/脏档案表现（关联挂到了离线条目，后续采集永远不下发）。"
                  "首查：①入参是否已是换算后形态（本块只收 645 人读地址，不要二次换算）；"
                  "②设备表里有没有同值异序的脏条目") % (
            BLOCK_TASK_ARCHIVE, meter_addr,
            "命中离线条目" if online is False else "找不到条目")
        return BlockResult(state=BLOCK_FAIL,
                           observation=Observation(values=values, complete=True,
                                                   detail=detail),
                           detail=detail, evidence_ids=job_ids)
    why = {1: "任务不存在", 2: "档案不在设备表（先建档或查地址换算）"}.get(
        fields.get("result"), "结果码 %s" % fields.get("result"))
    detail = "%s：关联被拒（%s）。地址字节序是首查项：本块已按存储序换算，仍被拒即先查 CCO 设备表" % (
        BLOCK_TASK_ARCHIVE, why)
    values["关联结果"] = "拒绝:<%s>" % fields.get("result")
    return BlockResult(state=BLOCK_FAIL,
                       observation=Observation(values=values, complete=True, detail=detail),
                       detail=detail, evidence_ids=job_ids)


# --------------------------------------------------------------------------- #
# ④ mclt.task_query —— 10H-F230 任务数量 + 位图对账
# --------------------------------------------------------------------------- #

def block_task_query(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.task_query``：10H-F230 查任务位图，判据 = 期望任务逐位对上。

    入参：``task_nos``（期望在位的任务号列表）/ ``expect_absent``（true = 判这些号
    **不在位**，删任务后用）。观测：``任务总数`` / ``任务位图`` / ``在位任务``。
    """
    target, error = require_target(params, AFN_ROUTE_QUERY, FN_TASK_BITMAP, BLOCK_TASK_QUERY)
    if target is None:
        return _invalid(error)
    action = block_action_params(params)
    task_nos = action.get("task_nos")
    if isinstance(task_nos, int):
        task_nos = [task_nos]
    if not isinstance(task_nos, Sequence) or isinstance(task_nos, (str, bytes)):
        return _invalid("%s 参数 task_nos 应为任务号列表（如 [1]）" % BLOCK_TASK_QUERY)
    want: List[int] = []
    for n in task_nos:
        v = int_of(n)
        if v is None or not 1 <= v <= 15:
            return _invalid("%s 任务号应为 1-15，收到 %r" % (BLOCK_TASK_QUERY, n))
        want.append(v)
    expect_absent = bool(action.get("expect_absent", False))

    cap, injected = resolve_simcon(ctx)
    skip = _gate_or_skip(cap, injected, BLOCK_TASK_QUERY)
    if skip is not None:
        return skip

    job_ids: List[str] = []
    try:
        steps = _single_step(cap, "查询采集任务数量与位图",
                             AFN_ROUTE_QUERY, FN_TASK_BITMAP, {},
                             AFN_ROUTE_QUERY, FN_TASK_BITMAP, 15.0, job_ids)
    except _VerifyUndetermined as exc:
        return _no_reply(exc.result, BLOCK_TASK_QUERY, "10H-F230 ", job_ids)
    step = steps[-1]
    fields = _task_bitmap_fields(_app_data_of(_hex_bytes_of(step.get("matched")),
                                              AFN_ROUTE_QUERY, _DT_TASK_BITMAP))
    if fields is None:
        detail = "%s：应答拿不到位图字段（matched=%s）" % (BLOCK_TASK_QUERY, step.get("matched"))
        return BlockResult(state=BLOCK_UNKNOWN,
                           observation=Observation(values={}, complete=False,
                                                   reason_code=OBS_INCOMPLETE, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    present = fields["present"]
    values = {"任务总数": fields["total"], "任务位图": "0x%08x" % fields["bitmap"],
              "在位任务": present}
    if expect_absent:
        leaked = [n for n in want if n in present]
        if leaked:
            detail = "%s：期望已删除的任务 %s 仍在位（位图 0x%08x）——删除未生效或未广播清除" % (
                BLOCK_TASK_QUERY, leaked, fields["bitmap"])
            return BlockResult(state=BLOCK_FAIL,
                               observation=Observation(values=values, complete=True, detail=detail),
                               detail=detail, evidence_ids=job_ids)
        detail = "%s：任务 %s 已不在位（位图 0x%08x，总数 %d）" % (
            BLOCK_TASK_QUERY, want, fields["bitmap"], fields["total"])
        return BlockResult(state=BLOCK_PASS,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    missing = [n for n in want if n not in present]
    if missing:
        detail = "%s：位图对账失败——期望在位 %s，实际在位 %s（配任务与位图按 bit 逐位对）" % (
            BLOCK_TASK_QUERY, want, present)
        return BlockResult(state=BLOCK_FAIL,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    detail = "%s：位图对账通过——任务 %s 在位（位图 0x%08x，总数 %d）" % (
        BLOCK_TASK_QUERY, want, fields["bitmap"], fields["total"])
    return BlockResult(state=BLOCK_PASS,
                       observation=Observation(values=values, complete=True, detail=detail),
                       detail=detail, evidence_ids=job_ids)


# --------------------------------------------------------------------------- #
# ⑤ mclt.task_delete —— 11H-F231 删除（单删 task_no / 全删 FF）
# --------------------------------------------------------------------------- #

def block_task_delete(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.task_delete``：11H-F231 删除采集任务，判据 = 回显接受。

    入参：``task_no``（单删）或 ``all=true``（全删 FF/0，广播清除）。
    观测：``删除动作`` / ``回显``。删除是否真生效由 mclt.task_query（expect_absent）独立证明。
    """
    target, error = require_target(params, AFN_ROUTE_SET, FN_TASK_CFG, BLOCK_TASK_DELETE)
    if target is None:
        return _invalid(error)
    action = block_action_params(params)
    if bool(action.get("all", False)):
        task_no, delete_label = 0xFF, "全删（FF/0 广播清除）"
    else:
        task_no = int_of(action.get("task_no"))
        if task_no is None or not 1 <= task_no <= 15:
            return _invalid("%s 参数 task_no 应为 1-15，或 all=true 全删" % BLOCK_TASK_DELETE)
        delete_label = "单删任务 %d" % task_no

    cap, injected = resolve_simcon(ctx)
    skip = _gate_or_skip(cap, injected, BLOCK_TASK_DELETE)
    if skip is not None:
        return skip

    job_ids: List[str] = []
    try:
        steps = _single_step(cap, delete_label, AFN_ROUTE_SET, FN_TASK_CFG,
                             {"task_no": task_no, "action": "delete"},
                             AFN_ROUTE_SET, FN_TASK_CFG, 15.0, job_ids)
    except _VerifyUndetermined as exc:
        return _no_reply(exc.result, BLOCK_TASK_DELETE, "11H-F231 ", job_ids)
    step = steps[-1]
    fields = _task_cfg_echo_fields(_app_data_of(_hex_bytes_of(step.get("matched")),
                                                AFN_ROUTE_SET, _DT_TASK_CFG))
    if fields is None:
        detail = "%s：回显帧拿不到结果字段（matched=%s）" % (BLOCK_TASK_DELETE, step.get("matched"))
        return BlockResult(state=BLOCK_UNKNOWN,
                           observation=Observation(values={}, complete=False,
                                                   reason_code=OBS_INCOMPLETE, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    values = {"删除动作": delete_label,
              "回显": "任务号 %s / 结果 %s" % (fields.get("task_no"), fields.get("result"))}
    ok = (fields.get("task_no") == task_no and fields.get("result") == 0) or \
         (task_no == 0xFF and fields.get("task_no") == 0xFF)
    if ok:
        detail = "%s：删除指令已接受（是否真清干净由 mclt.task_query expect_absent 证明）" % BLOCK_TASK_DELETE
        return BlockResult(state=BLOCK_PASS,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    detail = "%s：删除回显异常（%s）——单删回结果码 1 也算「本来就不存在」，由位图查询收口" % (
        BLOCK_TASK_DELETE, values["回显"])
    if task_no != 0xFF and fields.get("result") == 1:
        detail = "%s：任务 %d 本来就不存在（结果码 1），视同已删" % (BLOCK_TASK_DELETE, task_no)
        return BlockResult(state=BLOCK_PASS,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    return BlockResult(state=BLOCK_FAIL,
                       observation=Observation(values=values, complete=True, detail=detail),
                       detail=detail, evidence_ids=job_ids)


# --------------------------------------------------------------------------- #
# ⑥ mclt.wait_report —— 等 06H-F230（最终判据，只看 1376.2 上报）
# --------------------------------------------------------------------------- #

def block_wait_report(params: Any, ctx: Any = None) -> BlockResult:
    """``mclt.wait_report``：等 CCO 的 06H-F230 分钟采集上报，判据 = 帧到位且头段齐全。

    入参：``task_no``（期望任务号，缺省 1）/ ``meter_addr``（可选，期望表地址 645
    人读，帧内为正序原样直比）/ ``timeout_s``（缺省 120，上限 180——simcon verify
    240s 硬闸留余量）。观测：``任务号`` / ``表地址`` / ``协议`` / ``冻结时刻`` /
    ``内嵌645应答帧数``。载波侧 0x00E2/0x00E4 不在本判据内（排查时看帧库）。
    """
    target, error = require_target(params, AFN_REPORT, FN_MCLT_REPORT, BLOCK_WAIT_REPORT)
    if target is None:
        return _invalid(error)
    action = block_action_params(params)
    task_no = int_of(action.get("task_no", 1))
    if task_no is None or not 1 <= task_no <= 15:
        return _invalid("%s 参数 task_no 应为 1-15，收到 %r" % (BLOCK_WAIT_REPORT, action.get("task_no")))
    meter_addr = normalize_addr(action.get("meter_addr")) or None
    timeout_s = int_of(action.get("timeout_s", 120))
    if timeout_s is None or timeout_s <= 0:
        timeout_s = 120
    timeout_s = min(float(timeout_s), WAIT_REPORT_MAX_S)

    cap, injected = resolve_simcon(ctx)
    skip = _gate_or_skip(cap, injected, BLOCK_WAIT_REPORT)
    if skip is not None:
        return skip

    step = {
        "name": "等待分钟采集上报 06H-F230（任务 %d，窗口 %.0fs）" % (task_no, timeout_s),
        "recv_only": True,
        # 历史扫描语义（REQS-0061 盲测实测坑）：普通 recv 队列会被响应器/队列竞争
        # 吃掉帧——2026-12-25 13:53 实测 06-F230 每分钟 4 帧在到、匹配循环却饿死
        # 180s。rx_history 只读累积、匹配不消费，免疫该竞争；命中后自动应答一次。
        "expect_history": True,
        "expect": {"afn": AFN_REPORT, "fn": FN_MCLT_REPORT, "dir": "up"},
        "expect_timeout": timeout_s,
    }
    job_ids: List[str] = []
    result = call_verify(cap, [step])
    if result.get("job_id"):
        job_ids.append(str(result["job_id"]))
    steps = steps_of(result)
    if not steps:
        return _no_reply(result, BLOCK_WAIT_REPORT, "06H-F230 ", job_ids)
    got = steps[-1]
    fields = _mclt_report_fields(_app_data_of(_hex_bytes_of(got.get("matched")),
                                              AFN_REPORT, _DT_TASK_BITMAP))
    if fields is None:
        detail = "%s：窗口内没等到 06H-F230（%s）。首查三项：时钟闸是否过（配任务后要等" \
                 "一个请求周期）、任务/档案是否配成、电表冻结数据是否注册" % (
                     BLOCK_WAIT_REPORT, got.get("reason") or "超时")
        return BlockResult(state=BLOCK_FAIL,
                           observation=Observation(values={}, complete=False,
                                                   reason_code=OBS_TIMEOUT, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    values = {"任务号": fields["task_no"], "表地址": fields["addr"],
              "协议": fields["protocol"], "冻结时刻": fields["freeze_time"],
              "内嵌645应答帧数": fields["embedded_645"]}
    problems: List[str] = []
    if fields["task_no"] != task_no:
        problems.append("任务号 %s ≠ 期望 %d" % (fields["task_no"], task_no))
    if meter_addr and fields["addr"] != meter_addr:
        problems.append("表地址 %s ≠ 期望 %s" % (fields["addr"], meter_addr))
    if fields["protocol"] not in (2, 3):
        problems.append("协议类型 %s 非法" % fields["protocol"])
    if fields["embedded_645"] < 1:
        problems.append("无内嵌 645 应答帧（STA 报了空数据）")
    if problems:
        detail = "%s：06H-F230 已到但判据不符（%s）" % (BLOCK_WAIT_REPORT, "；".join(problems))
        return BlockResult(state=BLOCK_FAIL,
                           observation=Observation(values=values, complete=True, detail=detail),
                           detail=detail, evidence_ids=job_ids)
    detail = "%s：分钟采集上报到位——任务 %d / 表 %s / 协议 %d / 冻结 %s / 内嵌 %d 帧 645 应答" % (
        BLOCK_WAIT_REPORT, fields["task_no"], fields["addr"], fields["protocol"],
        fields["freeze_time"], fields["embedded_645"])
    return BlockResult(state=BLOCK_PASS,
                       observation=Observation(values=values, complete=True, detail=detail),
                       detail=detail, evidence_ids=job_ids)


# --------------------------------------------------------------------------- #
# 注册（import 时生效 + 幂等 register()）
# --------------------------------------------------------------------------- #

_BLOCKS: Tuple[Tuple[str, Any], ...] = (
    (BLOCK_PREPARE, block_meter_frozen_prepare),
    (BLOCK_TASK_CONFIG, block_task_config),
    (BLOCK_TASK_ARCHIVE, block_task_archive),
    (BLOCK_TASK_QUERY, block_task_query),
    (BLOCK_TASK_DELETE, block_task_delete),
    (BLOCK_WAIT_REPORT, block_wait_report),
)

for _bid, _fn in _BLOCKS:
    register_block(_bid, _fn)


def register() -> None:
    """幂等重注册（clear_registries 后测试用）。"""
    from case_runner.core.registry import has_block
    for bid, fn in _BLOCKS:
        if not has_block(bid):
            register_block(bid, fn)
