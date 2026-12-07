"""AI 验证 REST API：模拟集中器验证任务的 HTTP 入口。

独立 FastAPI 子应用（create_simcon_app），可独立运行（python -m
sim_concentrator.api --port 8781）或挂载到侦听台 create_app。

接口：
- GET  /api/simcon/status           串口/模块状态（含帧日志会话摘要）
- GET  /api/simcon/responders       列出当前生效应答规则（内置+覆盖）
- GET  /api/simcon/ports            列出可用串口
- POST /api/simcon/verify           执行一个验证任务，返回结论 JSON
- POST /api/simcon/step             单步语义执行：下发指定 afn/fn 或等待一帧（感知主动上报）
- GET  /api/simcon/frames           会话帧日志查询（本次下发过什么帧 / CCO 主动上报过什么帧 / 有无某类 afn 上行帧）
- GET  /api/simcon/session          当前会话与最近会话信息
- POST /api/simcon/open             打开串口
- POST /api/simcon/close            关闭串口

会话帧日志：每次 open（或 verify 自建临时串口）生成一个 FrameJournal 会话
（session_id = sc-*），tx/rx 帧逐条记录并入 data/logs/simcon/sc-*.jsonl 持久化。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, field_validator

from sim_concentrator.journal import SessionManager
from sim_concentrator.runner import execute_task, run_single_step
from sim_concentrator.responder import Responder
from sim_concentrator.scenario_codec import (
    ScenarioParamError,
    build_send,
    load_profile,
    normalise_afn,
    normalise_fn,
    validate_send,
    validate_steps,
)
from sim_concentrator import recipes as simcon_recipes
from shared.serial_mapping import SerialPortCatalog
from shared.serial_resources import SerialResourceRegistry
_LOG = logging.getLogger(__name__)

#: 软链正在被重建时打开会报 ENOENT（REQS-0051）。给几次短退避，总等待约 2s，
#: 够桥完成一次「拆口 → 重建 → 指好软链」（实测桥 reconcile 是秒级）。
_OPEN_RETRY_TIMES = 5
_OPEN_RETRY_DELAY_S = 0.5

#: 认作「设备节点暂时不存在」的 errno：ENOENT + ENXIO。
_MISSING_DEVICE_ERRNOS = {2, 6}


def _is_missing_device(exc: BaseException) -> bool:
    """异常是不是「设备节点暂时不存在」（软链断了/正在重建）。"""
    errno = getattr(exc, "errno", None)
    if errno in _MISSING_DEVICE_ERRNOS:
        return True
    text = str(exc).lower()
    if "no such file" in text or "could not open port" in text:
        return True
    # pyserial 的 SerialException 常把 errno 塞在 message 里（[Errno 2] ...）
    return "errno 2" in text or "errno 6" in text


from sim_concentrator.serial_io import (
    SerialIO,
    list_serial_port_details,
    resolve_serial_config,
)


# ---------------------------------------------------------------------------
# Pydantic 模型
# ---------------------------------------------------------------------------
class RecipeRunRequest(BaseModel):
    """执行常用步骤（recipe）的请求：参数覆盖。"""
    overrides: Dict[str, Any] = {}


class OpenSpec(BaseModel):
    # 所有字段均可省略；省略时采用 config/serial_ports.json 的 simcon 映射默认值。
    port: Optional[str] = None
    mapping_id: Optional[str] = None
    baudrate: Optional[int] = None
    bytesize: Optional[int] = None
    parity: Optional[str] = None
    stopbits: Optional[int] = None


class SendSpec(BaseModel):
    afn: int = 0
    seq: int = 0
    rtsa: Optional[str] = None
    msaa: int = 0x01
    pw: int = 0
    userdata: Any = b""


class ExpectSpec(BaseModel):
    afn: Optional[int] = None
    dir: Optional[str] = None
    nested: Optional[bool] = None
    fields: Optional[Dict[str, Any]] = None
    nested_fields: Optional[List[Dict[str, Any]]] = None
    any: Optional[bool] = None


class StepSpec(BaseModel):
    name: Optional[str] = None
    send: Optional[Dict[str, Any]] = None
    expect: Optional[Dict[str, Any]] = None
    expect_timeout: float = 5.0
    expect_no_reply: bool = False
    responders: Optional[List[Dict[str, Any]]] = None


class VerifyTask(BaseModel):
    id: Optional[str] = "verify.task"
    port: Optional[str] = None
    mapping_id: Optional[str] = None
    baudrate: Optional[int] = None
    bytesize: Optional[int] = None
    parity: Optional[str] = None
    stopbits: Optional[int] = None
    enable_responder: bool = True
    fail_fast: bool = True
    responders: Optional[List[Dict[str, Any]]] = None
    steps: List[Dict[str, Any]] = []

    @field_validator("steps", mode="before")
    @classmethod
    def _check_steps_afn_fn(cls, value):
        """请求体解析阶段就拦下 steps[].send.afn/fn 写法错误（→ 422）。

        必须在进执行器之前拦：执行器会捕获构帧异常并写成 step result=fail，
        参数写错就伪装成「设备不响应」污染用例结论。
        """
        validate_steps(value)
        return value


class StepRequest(BaseModel):
    """单步语义执行请求（ADR-5：send 只写 afn/fn+params，raw 报错）。

    REQS-0027：expect_timeout=None 时按 expect_rules per-Fn 档位自动取值
    （默认 5s / 单抄 59s / 并抄 99s）；auto_expect=True 且未显式给 expect 时
    按规则库自动生成默认 expect（显式 expect 可覆盖）。
    """
    send: Optional[Dict[str, Any]] = None
    profile: Optional[str] = None
    expect: Optional[Dict[str, Any]] = None
    expect_timeout: Optional[float] = None
    auto_expect: bool = True
    expect_no_reply: bool = False
    recv_only: bool = False
    enable_responder: bool = True
    name: Optional[str] = None
    # 串口目标：与 VerifyTask 同口径。缺了这几个字段，页面传 mapping_id 会被
    # Pydantic 静默丢弃 → 后端退回自动选口（/dev/ttyS0）报 Input/output error
    # （2026-11-19 现场：工作台重启后点「下发」必现）。
    port: Optional[str] = None
    mapping_id: Optional[str] = None
    baudrate: Optional[int] = None
    bytesize: Optional[int] = None
    parity: Optional[str] = None
    stopbits: Optional[int] = None

    @field_validator("send", mode="before")
    @classmethod
    def _check_send_afn_fn(cls, value):
        """单步下发的 send.afn/fn 同样在请求解析阶段拦（→ 422）。"""
        validate_send(value)
        return value


class BuildRequest(BaseModel):
    """语义化构帧预览请求：只经 scenario_codec 计算帧字节，不触串口。"""
    afn: Any
    fn: Any
    params: Dict[str, Any] = {}
    direction: str = "down"
    profile: Optional[str] = None
    seq: int = 1

    @field_validator("afn", "fn", mode="before")
    @classmethod
    def _check_afn_fn(cls, value, info):
        """构帧预览的 afn/fn 写法校验（只校验，不改值，build_send 语义不变）。"""
        if info.field_name == "afn":
            normalise_afn(value)
        else:
            normalise_fn(value)
        return value


class Mclt11E3PreviewRequest(BaseModel):
    """REQS-0037：11E3 下行 APS 域构帧预览请求（只构帧不发送）。

    freeze_time 必填（"YYYY-MM-DD HH:MM[:SS]"）：预览无执行上下文，
    auto 语义（取最近存数冻结时刻）由前端查 /store/mclt 后显式填入。
    """
    task_id: int
    freeze_time: str
    protocol: int = 3
    dst: Optional[str] = None
    addr_wire: Optional[str] = None
    meter_type: Optional[int] = None
    ssn: int = 1


class BatchReadRequest(BaseModel):
    """并发抄表任务创建请求（REQS-0027 G5）。"""
    meters: List[str] = []
    max_concurrent: int = 5
    mode: str = "single"            # single=02H-F1 单抄 / batch=F1H-F1 并发抄表
    protocol_type: int = 2          # 00 透明 / 02=645-2007 / 03=698.45
    item: str = "02010100"          # 4 字节 DI（8 位 hex），默认 A 相电压
    addr_mode: str = "wire"         # wire=CCO 档案/10H-F2 地址；bcd=标准 645 BCD
    timeout: Optional[float] = None  # 缺省按 expect_rules 档位（单抄59s/并抄99s）
    profile: Optional[str] = None
    port: Optional[str] = None
    mapping_id: Optional[str] = None


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------
def _addr_direction_echo(params: Any) -> dict:
    """把「传入地址 → 线上实际字节 → 反序后」摆清楚，供调用方核对方向。

    背景（2026-12-02）：BCD 地址在线上是整字节反序（协议规定多字节低字节在前），
    这层反转是隐式的。删档时传了正序地址，线上却发反序，CCO 找不到该条只回
    普通确认，档案数目不变——现象像「CCO 不删」，实则方向错了。
    本函数不改行为，只把方向摆到响应里，让人一眼看出传的和发的不一样。
    """
    if not isinstance(params, dict):
        return {}
    raw = params.get("meters") or params.get("meter_addrs") or params.get("addr")
    if raw is None:
        return {}
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out = []
    for item in items:
        text = str(item or "").strip()
        if len(text) != 12 or not text.isdigit():
            continue
        wire = bytes.fromhex(text)[::-1].hex().upper()
        out.append({
            "传入": text,
            "线上字节": wire,
            "是否反序": wire != text,
            "说明": ("线上按低字节在前发送，与你传入的顺序相反；"
                     "如果要让线上发出 Z，传入值应为 Z 的反序"
                     if wire != text else
                     "该地址反序后与自身相同（如全同数字），方向不影响结果"),
        })
    return {"addresses": out} if out else {}


def create_simcon_app(prefix: str = "/api/simcon", resource_registry: SerialResourceRegistry | None = None,
                      journal_dir=None) -> FastAPI:
    """创建模拟集中器子应用。

    prefix 控制路由前缀：
    - 默认 "/api/simcon"：独立运行（端口 8781）或直接作为根挂载时使用，路由为 /api/simcon/*。
    - 传入 "" 时路由为相对路径（/status、/ports...），供 module_log 挂载到 /api/simcon 使用
      （app.mount("/api/simcon", create_simcon_app(prefix=""))，避免双前缀）。
    journal_dir：会话帧日志目录（缺省 data/logs/simcon；测试注入 tmp_path）。
    """
    app = FastAPI(title="模拟集中器验证工具", version="0.2.0")
    catalog = SerialPortCatalog.load()
    app.state.serial_port_catalog = catalog
    app.state.serial_resource_registry = resource_registry or SerialResourceRegistry()
    _holder = {"io": None, "lock": threading.Lock(),
               "selfheal_count": 0, "selfheal_last": None}
    # REQS-0013：1376.2 收发库（单文件 sqlite），会话帧同步落库；缺失时降级为纯帧日志。
    _store = None
    try:
        from sim_concentrator.store import ListenerStore
        _store = ListenerStore()
    except Exception:
        _store = None
    app.state.simcon_store = _store
    # 会话帧日志：open/verify 产生的会话都登记在此，供 /frames /session 查询
    _sessions = SessionManager(log_dir=journal_dir, store=_store)
    app.state.simcon_sessions = _sessions
    app.state.simcon_step_state = {"profile": None, "seq": 0, "lock": threading.Lock()}
    # REQS-0027 G5：并发抄表任务注册表（job_id → BatchReadJob）
    app.state.simcon_batch_jobs = {}

    def _resolve(
        port: Optional[str] = None,
        mapping_id: Optional[str] = None,
        baudrate: Optional[int] = None,
        bytesize: Optional[int] = None,
        parity: Optional[str] = None,
        stopbits: Optional[int] = None,
    ) -> dict[str, Any]:
        return resolve_serial_config(
            port,
            mapping_id=mapping_id,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            catalog=catalog,
        )

    def _port_details() -> list[dict[str, Any]]:
        # simcon 无固定映射：展示所有未映射实际端口（含离线映射项供 UI 标记）。
        details = [
            detail for detail in list_serial_port_details(catalog)
            if detail.get("usage") in ("", "simcon")
        ]
        details = sorted(details, key=lambda detail: (
            0 if detail.get("mapping_id") == "simcon" else 1,
            str(detail.get("device", "")),
        ))
        try:
            from shared.serial_tags import SerialTagStore

            return SerialTagStore().merge_port_details(details)
        except Exception:  # noqa: BLE001 - 标签层故障不影响串口枚举
            return details

    def _io() -> Optional[SerialIO]:
        """只读地取当前通道 —— **诊断用**，不动会话。

        ``status`` / ``handle_status`` / ``current_port`` 走这里：它们要如实报告
        「句柄已经指向旧设备」这件事，不能替用户悄悄重建，否则真出事时看不出来。
        """
        with _holder["lock"]:
            return _holder["io"]

    def _io_live() -> Optional[SerialIO]:
        """取**可用**通道（REQS-0051 自愈）：假活就地重建，其余情况原样返回。

        执行路径（step / verify / batch / recipe）走这里。原来它们都是
        ``io = _io(); if io is None or not io.is_open(): 自建`` ——「开着」就复用。
        2026-12-07 实测：别处重建口后句柄指着旧 pts，``is_open()`` 仍是 true，
        于是死通道被一路复用到第一个字节，报 ``[Errno 5]``，用例整轮 blocked，
        只能人工 ``close`` 再开。

        这里判死即重建，调用方不需要知道；重建沿用通道当前的端口与串口参数。
        返回 ``None`` 表示「本来就没打开」，由调用方按自己的配置自建。
        """
        io = _io()
        if io is None or not io.is_open():
            return None
        if not _io_dead(io):
            return io
        detail = ""
        try:
            detail = str((io.handle_state() or {}).get("detail") or "")
        except Exception:  # noqa: BLE001
            pass
        with _holder["lock"]:
            _holder["selfheal_count"] = int(_holder.get("selfheal_count") or 0) + 1
            _holder["selfheal_last"] = {
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "detail": detail,
                "port": getattr(io, "port", ""),
            }
        _LOG.warning("simcon 通道假死（%s），已自动重建会话", detail or "句柄失效")
        return _open_io({
            "port": getattr(io, "port", ""),
            "baudrate": getattr(io, "baudrate", 9600),
            "bytesize": getattr(io, "bytesize", 8),
            "parity": getattr(io, "parity", "N"),
            "stopbits": getattr(io, "stopbits", 1),
            "port_identity": getattr(io, "port_identity", None) or {},
        })

    def _auto_ack_responder() -> Responder:
        """常驻自动应答器：模块主动上报回确认，**外加 14H-F2 时钟应答**。

        06H-F230 采集上报、06H-F3 工况变动、03H-F10 运行模式 → 00H-F1（用户拍板
        2026-11-02，防 CCO 重复上报）；REQS-0037 的入库/分桶能力不变。

        14H-F2（路由请求集中器时钟）必须**常驻**应答（2026-12-02，用户口径）：
        CCO 上电后靠「哪个波特率下收到 14H-F2 的应答」判定本地总线档位
        （日志特征 aps_bpsCheck_state.c、bps 9600/115200 轮换 + bpsCheck_state0
        trycnt 递增）。没有这个应答，CCO 会一直 bpsCheck 换档、永远认不到模拟
        集中器，表现为「下行帧收得到、上行应答一条也收不到」——这正是自动应答
        要解决的问题（原来 14F2 只在 step 内的规则表里，平时不生效）。
        """
        return Responder(override_rules=[
            {"id": "autoack.06f230", "match": {"afn": 0x06, "fn": 230},
             "reply": {"afn": 0x00, "fn": 1, "format": "local"}},
            {"id": "autoack.06f3", "match": {"afn": 0x06, "fn": 3},
             "reply": {"afn": 0x00, "fn": 1, "format": "local"}},
            {"id": "autoack.03f10", "match": {"afn": 0x03, "fn": 10},
             "reply": {"afn": 0x00, "fn": 1, "format": "local"}},
            # 波特率档位判据：回 14H-F2 + 6 字节 BCD 当前时间
            {"id": "autoack.14f2", "match": {"afn": 0x14, "fn": 2},
             "reply": {"afn": 0x14, "fn": 2, "userdata_builder": "clock"}},
        ], builtin=False)

    def _io_mismatch(io: SerialIO, resolved: dict[str, Any]) -> bool:
        """已开通道与目标配置是否不一致（端口或串口参数）。

        不一致时不能静默复用旧通道：否则页面/Profile 明明换了口或波特率，
        实际仍在旧口上收发——现象正是「下发无应答」，且应用结果还报成功
        （2026-11-19 复现：Profile 指向 ecu-biz/COM28，实占仍是 simcon/COM11）。
        """
        if str(getattr(io, "port", "")) != str(resolved.get("port", "")):
            return True
        for key in ("baudrate", "bytesize", "parity", "stopbits"):
            current = getattr(io, key, None)
            if current is not None and key in resolved and current != resolved[key]:
                return True
        return False

    def _io_dead(io: SerialIO) -> bool:
        """已开通道是不是**假活**（REQS-0051）：句柄还开着、状态看着正常，其实用不了。

        两处实测缺口都归到这里：
        - 别处重建口后，句柄指向已失效的旧 pts → 一写就 ``[Errno 5]``；
        - 软链被拆掉/重建中 → 再写 ``ENOENT``。

        原先 ``_open_io`` 复用一个已打开的通道时只看「端口名 + 串口参数」是否一致，
        这两类病态参数全对，于是把死通道当成好的返回给调用方，直到第一个字节
        写失败才暴露，表现为用例 blocked、要人工 close/再 open 才恢复。

        判死就重建会话：调用方（step / verify / batch / 页面）都不需要知道。
        """
        probe = getattr(io, "handle_state", None)
        if not callable(probe):
            return False
        try:
            return str((probe() or {}).get("state") or "") == "stale"
        except Exception:  # noqa: BLE001 - 体检本身异常不能把正常通道判死
            return False

    def _open_io(resolved: dict[str, Any]) -> SerialIO:
        stale = None
        with _holder["lock"]:
            io = _holder["io"]
            if io is not None and io.is_open():
                if not _io_mismatch(io, resolved) and not _io_dead(io):
                    return io
                # 换口/换参数：先把旧通道摘下来，锁外关闭（close 会等读写线程退出）
                stale, _holder["io"] = io, None
        if stale is not None:
            journal = getattr(stale, "journal", None)
            stale.close()
            if journal is not None:
                _sessions.finalize(journal)
        # 软链正在被重建的那几秒里，打开会直接报 ENOENT（REQS-0051 第二种症状）。
        # 这不是配置错，等桥把软链指好就正常；给几次短退避再放弃，别让调用方
        # 替我们重试（原先只能人工等一会儿再 open）。
        last_exc: Optional[BaseException] = None
        for attempt in range(_OPEN_RETRY_TIMES):
            journal = _sessions.open_session(str(resolved["port"]))
            io = SerialIO(
                port=resolved["port"],
                baudrate=resolved["baudrate"],
                bytesize=resolved["bytesize"],
                parity=resolved["parity"],
                stopbits=resolved["stopbits"],
                port_identity=resolved["port_identity"],
                resource_registry=app.state.serial_resource_registry,
                journal=journal,
                auto_responder=_auto_ack_responder(),
            )
            try:
                io.open()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                try:
                    _sessions.finalize(journal)
                except Exception:  # noqa: BLE001
                    pass
                if attempt + 1 < _OPEN_RETRY_TIMES and _is_missing_device(exc):
                    time.sleep(_OPEN_RETRY_DELAY_S)
                    continue
                raise
            with _holder["lock"]:
                _holder["io"] = io
            return io
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("串口打开失败：未取得可用通道")

    def _close_io() -> None:
        with _holder["lock"]:
            io, _holder["io"] = _holder["io"], None
        if io is not None:
            journal = getattr(io, "journal", None)
            io.close()
            if journal is not None:
                _sessions.finalize(journal)

    # P4：把 open/close 服务函数暴露到 state，供统一工作台 SerialProfileApplier
    # 以适配器方式注入（不经 HTTP 回调，避免服务层自调网络）。
    def simcon_open_io(resolved: dict[str, Any]) -> None:
        _open_io(resolved)

    def simcon_close_io() -> None:
        _close_io()

    def simcon_current_port() -> Optional[str]:
        """当前真正打开的端口（None=未打开）。

        Profile 应用必须读这个活状态，不能依赖调用方自己缓存的「上次打开的口」：
        页面 `/api/simcon/open` 不经适配器，缓存会过期，导致「换了口却报
        unchanged」的假成功。
        """
        io = _io()
        if io is None or not io.is_open():
            return None
        return getattr(io, "port", None)

    app.state.simcon_open_io = simcon_open_io
    app.state.simcon_close_io = simcon_close_io
    app.state.simcon_current_port = simcon_current_port
    app.state.simcon_catalog = catalog

    def simcon_handle_status() -> dict[str, Any]:
        """当前通道的句柄体检（进程内注入用，等价于 ``GET /status`` 的 handle 字段）。

        2026-12-04：工作台的设备口常驻要判断「口还活着吗」，不能只看 ``open``——
        桥重建 PTY 后句柄可能仍指着旧 pts，``open`` 一直是 true 却收发不了。
        工作台与 simcon 是同一进程，这里直接读，不经 HTTP 回调。
        """
        io = _io()
        if io is None:
            return {"state": "closed", "detail": "串口未打开"}
        if not hasattr(io, "handle_state"):
            return {"state": "ok" if io.is_open() else "closed", "detail": ""}
        return io.handle_state()

    app.state.simcon_handle_status = simcon_handle_status
    app.state.simcon_status = simcon_handle_status

    # -- 任务/单步执行核心：HTTP 路由与 AI 控制面（进程内注入）共用 -------------
    def _run_verify_task(task_payload: dict) -> dict:
        """执行一个验证任务；会话帧日志随任务写入并登记（临时串口用后保留日志）。"""
        resolved = _resolve(
            task_payload.get("port"), task_payload.get("mapping_id"),
            task_payload.get("baudrate"), task_payload.get("bytesize"),
            task_payload.get("parity"), task_payload.get("stopbits"),
        )
        if not task_payload.get("steps"):
            # 空任务/无步骤：不碰串口，但仍返回可审计的映射解析结果。
            return {
                "task_id": task_payload.get("id", "verify.task"),
                "port": resolved["port"],
                "baudrate": resolved["baudrate"],
                "mapping_id": resolved["mapping_id"],
                "port_identity": resolved["port_identity"],
                "steps": [],
                "summary": {"total": 0, "pass": 0, "fail": 0, "verdict": "fail"},
            }
        task_payload = dict(task_payload)
        task_payload.update(resolved)
        io = _io_live()
        if io is None or not io.is_open():
            # 任务自带串口参数：自建并独占，执行后关闭（帧日志会话保留可查）。
            journal = _sessions.open_session(str(resolved["port"]))
            io = SerialIO(
                port=resolved["port"],
                baudrate=resolved["baudrate"],
                bytesize=resolved["bytesize"],
                parity=resolved["parity"],
                stopbits=resolved["stopbits"],
                port_identity=resolved["port_identity"],
                resource_registry=app.state.serial_resource_registry,
                journal=journal,
            )
            io.open()
            try:
                return execute_task(task_payload, io=io, journal=journal)
            finally:
                io.close()
                _sessions.finalize(journal)
        return execute_task(task_payload, io=io)

    def _run_step_task(payload: dict) -> dict:
        """单步语义执行；串口未开时按 simcon 映射自动打开。"""
        io = _io_live()
        if io is None or not io.is_open():
            resolved = _resolve(
                payload.get("port"), payload.get("mapping_id"),
                payload.get("baudrate"), payload.get("bytesize"),
                payload.get("parity"), payload.get("stopbits"),
            )
            io = _open_io(resolved)
        step_state = app.state.simcon_step_state
        with step_state["lock"]:
            profile_id = payload.get("profile") or step_state["profile"] or "anhui"
            step_state["profile"] = str(profile_id)
            step_state["seq"] += 1
            seq = int(step_state["seq"])
        profile = load_profile(str(profile_id))
        return run_single_step(
            io,
            send=payload.get("send"),
            profile=profile,
            expect=payload.get("expect"),
            expect_timeout=(None if payload.get("expect_timeout") is None
                            else float(payload.get("expect_timeout"))),
            auto_expect=bool(payload.get("auto_expect", True)),
            expect_no_reply=bool(payload.get("expect_no_reply")),
            recv_only=bool(payload.get("recv_only")),
            enable_responder=bool(payload.get("enable_responder", True)),
            name=str(payload.get("name") or "单步"),
            seq=seq,
        )

    def simcon_frames(*, session_id: str | None = None, direction: str | None = None,
                      updown: str | None = None, afn: str | None = None,
                      fn: str | None = None, kind: str | None = None,
                      run_id: str | None = None, after_seq: int = 0,
                      limit: int = 100) -> dict:
        journal = _sessions.resolve(session_id)
        if journal is None:
            raise LookupError("当前没有帧日志会话（先 open 串口或执行 verify/step）")
        return journal.query(
            direction=direction, updown=updown, afn=afn, fn=fn,
            kind=kind, run_id=run_id, after_seq=after_seq, limit=limit,
        )

    def simcon_session() -> dict:
        current = _sessions.current_or_latest()
        return {
            "current": current.info() if current is not None else None,
            "sessions": _sessions.list_info(),
        }

    def simcon_open(spec: dict | None = None) -> dict:
        spec = dict(spec or {})
        resolved = _resolve(
            spec.get("port"), spec.get("mapping_id"),
            spec.get("baudrate"), spec.get("bytesize"),
            spec.get("parity"), spec.get("stopbits"),
        )
        io = _open_io(resolved)
        journal = getattr(io, "journal", None)
        return {
            "open": True,
            "port": io.port,
            "mapping_id": resolved["mapping_id"],
            "port_identity": io.port_identity,
            "session_id": journal.session_id if journal is not None else None,
        }

    # REQS-0018：1376.2 收发库只读查询访问器（供 AI 控制面经进程内注入，不经 HTTP 回调）。
    def _simcon_store_or_raise():
        if _store is None:
            raise LookupError("1376.2 收发库未启用（初始化失败或依赖缺失）")
        return _store

    def simcon_store_snapshots(*, afn: str | None = None, fn: str | None = None,
                               limit: int = 20) -> dict:
        return {"items": _simcon_store_or_raise().list_snapshots(afn=afn, fn=fn, limit=limit)}

    def simcon_store_snapshot_items(snapshot_id: int) -> dict:
        return {"items": _simcon_store_or_raise().snapshot_items(int(snapshot_id))}

    def simcon_store_events(*, limit: int = 50) -> dict:
        return {"items": _simcon_store_or_raise().list_report_events(limit=limit)}

    def simcon_store_mclt(*, limit: int = 100) -> dict:
        """06H-F230 分钟采集上报记录（REQS-0037，新→旧）。"""
        return {"items": _simcon_store_or_raise().list_report_mclt_data(limit=limit)}

    # P4+：把执行核心提升到 state，供统一工作台/AI 控制面进程内注入（不经 HTTP 回调）。
    app.state.simcon_run_verify = _run_verify_task
    app.state.simcon_run_step = _run_step_task
    app.state.simcon_frames = simcon_frames
    app.state.simcon_session = simcon_session
    app.state.simcon_open = simcon_open
    app.state.simcon_store_snapshots = simcon_store_snapshots
    app.state.simcon_store_snapshot_items = simcon_store_snapshot_items
    app.state.simcon_store_events = simcon_store_events
    app.state.simcon_store_mclt = simcon_store_mclt

    @app.get(f"{prefix}/status")
    async def status():
        io = _io()
        journal = getattr(io, "journal", None) if io is not None else None
        return {
            "open": io is not None and io.is_open(),
            "port": io.port if io is not None else None,
            "port_identity": io.port_identity if io is not None else None,
            "mapping_error": catalog.mapping_error,
            "pending_frames": io.pending_frames() if io is not None else 0,
            "dropped_frames": (io.dropped_frames() if io is not None and
                               hasattr(io, "dropped_frames") else 0),
            "session": journal.info() if journal is not None else None,
            # 通道假死自检（2026-12-03）：「打开着」不等于「还连着」。
            # 桥报 streaming、句柄却指向被重建前的旧 pts 时，这里会给出 stale
            # + 该重建哪个口的说明，上层据此在跑用例之前就报出来。
            "handle": (io.handle_state() if io is not None and
                       hasattr(io, "handle_state") else None),
        }

    @app.get(f"{prefix}/ports")
    async def ports():
        port_details = _port_details()
        return {
            "ports": [str(detail["device"]) for detail in port_details],
            "port_details": port_details,
            "mapping_error": catalog.mapping_error,
        }

    @app.get(f"{prefix}/responders")
    async def responders():
        r = Responder()
        return {"rules": r.list_rules()}

    @app.get(f"{prefix}/expect_rules")
    async def expect_rules_endpoint():
        """应答预期规则库（REQS-0027 G2/G3）：映射表 + 否认码语义 + 超时档位。"""
        from sim_concentrator import expect_rules as er
        return er.load()

    @app.get(f"{prefix}/settings")
    async def simcon_settings_get():
        """simcon 全局设置（当前值 + 字段说明）。

        目前只有 query_start_base：10H-F2 从节点起始序号基址。
        现场口径（2026-11-19）：本场模块档案 1 起编号——
        start=0 回「总数量对、本次应答数量 0」的空壳，start=1 才回明细。
        """
        from shared.simcon_settings import SimconSettingsStore
        return SimconSettingsStore().public()

    @app.post(f"{prefix}/settings")
    async def simcon_settings_post(payload: Dict[str, Any]):
        """保存 simcon 全局设置（落盘 data/runtime/simcon_settings.json）。

        入参：{"query_start_base": 0|1}（部分字段也接受，只更新给出的键）。
        """
        from shared.simcon_settings import SimconSettingsStore
        store = SimconSettingsStore()
        merged = store.load()
        for key in ("query_start_base",):
            if key in payload:
                merged[key] = payload[key]
        path = store.save(merged)
        return {"saved": True, "path": str(path), **store.public()}

    @app.post(f"{prefix}/open")
    async def open_serial(request: OpenSpec):
        try:
            resolved = _resolve(
                request.port, request.mapping_id, request.baudrate,
                request.bytesize, request.parity, request.stopbits,
            )
            io = _open_io(resolved)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"串口打开失败：{exc}") from exc
        journal = getattr(io, "journal", None)
        return {
            "open": True,
            "port": io.port,
            "mapping_id": resolved["mapping_id"],
            "port_identity": io.port_identity,
            "session_id": journal.session_id if journal is not None else None,
            "baudrate": getattr(io, "baudrate", resolved["baudrate"]),
            "bytesize": getattr(io, "bytesize", resolved["bytesize"]),
            "parity": getattr(io, "parity", resolved["parity"]),
            "stopbits": getattr(io, "stopbits", resolved["stopbits"]),
        }

    @app.post(f"{prefix}/close")
    async def close_serial():
        _close_io()
        return {"open": False}

    # ---- 常用步骤（recipe）restful 子资源（REQS-0028）----
    @app.get(f"{prefix}/recipes")
    async def recipe_list():
        """列目录：所有可用 recipe 的元信息（id/name/description/params）。"""
        return {"recipes": simcon_recipes.list_recipes()}

    @app.get(f"{prefix}/recipes/{{recipe_id}}")
    async def recipe_detail(recipe_id: str):
        """单个 recipe 详情（含参数定义）。"""
        try:
            return simcon_recipes.get_recipe(recipe_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"recipe 不存在: {recipe_id}")

    @app.post(f"{prefix}/recipes/{{recipe_id}}/run")
    async def recipe_run(recipe_id: str, request: RecipeRunRequest):
        """执行常用步骤：一次调用完成整套流程并返回判定结果。

        复用当前已打开的串口（_io()）；未打开则按 recipe 配置自建。
        body: {"overrides": {参数key: 值}}。
        """
        try:
            io = _io_live()
            # 复用当前 open 的串口；未打开时 recipe 自建
            return simcon_recipes.run_recipe(
                recipe_id, request.overrides, io=io if (io and io.is_open()) else None)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"recipe 执行失败：{exc}") from exc

    @app.post(f"{prefix}/verify")
    async def verify(task: VerifyTask):
        """执行验证任务并返回逐步判定 + 汇总结论 JSON。"""
        try:
            return _run_verify_task(task.model_dump())
        except ScenarioParamError as exc:
            # 参数写错是 4xx，不是「设备不响应」；不能混进 409 的执行失败。
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"验证任务执行失败：{exc}") from exc

    @app.post(f"{prefix}/step")
    async def step(request: StepRequest):
        """单步语义执行：下发指定 afn/fn 或等待一帧（感知 CCO 主动上报）。"""
        try:
            return _run_step_task(request.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"单步执行失败：{exc}") from exc

    @app.post(f"{prefix}/build")
    async def build_frame(request: BuildRequest):
        """语义化构帧预览（reqs/0010 P4）：scenario_codec 只算不发，供 UI 帧预览。"""
        try:
            profile = load_profile(request.profile or "anhui")
            data = build_send(
                {"afn": request.afn, "fn": request.fn, "direction": request.direction,
                 "params": request.params},
                profile, seq=request.seq or 1,
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"构帧失败：{exc}") from exc
        out = {"hex": data.hex(" ").upper(), "length": len(data)}
        # 地址方向对照（2026-12-02）：BCD 地址在线上是「整字节反序」（协议规定
        # 多字节低字节在前）。这层反转对调用方是隐式的——删档时传了正序地址，
        # 线上却发反序，CCO 找不到该条只回确认，档案纹丝不动，极难自查。
        # 这里把「传入值 → 线上实际字节 → 反序后」摆到响应里，方向一眼可见。
        out["addr_echo"] = _addr_direction_echo(request.params)
        return out

    @app.post(f"{prefix}/mclt/11e3_preview")
    async def mclt_11e3_preview(request: Mclt11E3PreviewRequest):
        """11E3 下行 APS 域构帧预览（REQS-0037）：只经 mclt_e3 构帧，不发送。

        下发通道待定（本仓库尚无 11E3 本地口承载 Fn），预览 hex 供协议工具
        下发；字段布局见 mclt_e3.build_11e3_down 模块注释（24B，字节级对齐
        BENCH-v5-taskid-RECOVERED.md 证据帧）。
        """
        try:
            from sim_concentrator.mclt_e3 import build_11e3_down
            kw: dict[str, Any] = {
                "task_id": int(request.task_id),
                "freeze_time": str(request.freeze_time),
                "protocol": int(request.protocol),
                "ssn": int(request.ssn),
            }
            if request.dst is not None:
                kw["dst"] = str(request.dst)
            if request.addr_wire is not None:
                kw["addr_wire"] = str(request.addr_wire)
            if request.meter_type is not None:
                kw["meter_type"] = int(request.meter_type)
            raw = build_11e3_down(**kw)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"11E3 构帧失败：{exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"11E3 构帧异常：{exc}") from exc
        return {"hex": raw.hex(" ").upper(), "length": len(raw)}

    @app.get(f"{prefix}/frames")
    async def frames(
        session_id: str = "",
        direction: str = "",
        updown: str = "",
        afn: str = "",
        fn: str = "",
        kind: str = "",
        run_id: str = "",
        after_seq: int = 0,
        limit: int = 100,
    ):
        """会话帧日志查询：默认当前会话；direction=tx|rx、updown=up 即 CCO 主动上报。"""
        journal = _sessions.resolve(session_id or None)
        if journal is None:
            raise HTTPException(
                status_code=404,
                detail="当前没有帧日志会话（先 open 串口或执行 verify/step）")
        return journal.query(
            direction=direction or None, updown=updown or None,
            afn=afn or None, fn=fn or None, kind=kind or None,
            run_id=run_id or None, after_seq=after_seq, limit=limit,
        )

    @app.get(f"{prefix}/session")
    async def session():
        current = _sessions.current_or_latest()
        return {
            "current": current.info() if current is not None else None,
            "sessions": _sessions.list_info(),
        }

    # ---- REQS-0027：并发抄表滑窗任务 + 统一抄读汇总 + 上报分桶 --------------
    def _batch_create(payload: dict) -> dict:
        meters = [str(m).strip() for m in (payload.get("meters") or []) if str(m).strip()]
        if not meters:
            raise ValueError("meters 不能为空（12 位表地址列表）")
        io = _io_live()
        if io is None or not io.is_open():
            io = _open_io(_resolve(
                payload.get("port"), payload.get("mapping_id"),
                payload.get("baudrate"), payload.get("bytesize"),
                payload.get("parity"), payload.get("stopbits"),
            ))
        profile = load_profile(str(payload.get("profile") or "anhui"))
        with app.state.simcon_step_state["lock"]:
            app.state.simcon_step_state["seq"] += len(meters)
            seq_start = int(app.state.simcon_step_state["seq"])
        from sim_concentrator.batch import BatchReadJob
        from sim_concentrator.deep_app import precheck_max_concurrent
        max_concurrent = precheck_max_concurrent(
            int(payload.get("max_concurrent") or 5))  # 否认 109 口径前置校验
        job = BatchReadJob(
            io, meters,
            max_concurrent=max_concurrent,
            mode=str(payload.get("mode") or "single"),
            protocol_type=int(payload.get("protocol_type") or 2),
            item=str(payload.get("item") or "02010100"),
            addr_mode=str(payload.get("addr_mode") or "wire"),
            timeout=(None if payload.get("timeout") is None else float(payload["timeout"])),
            profile=profile, seq_start=seq_start,
        )
        app.state.simcon_batch_jobs[job.id] = job
        job.start()
        return job.snapshot()

    def _batch_get(job_id: str) -> dict:
        job = app.state.simcon_batch_jobs.get(job_id)
        if job is None:
            raise LookupError(f"任务不存在: {job_id}")
        return job.snapshot()

    def _batch_list() -> dict:
        jobs = {jid: job.snapshot() for jid, job in app.state.simcon_batch_jobs.items()}
        return {"jobs": jobs}

    def _batch_stop(job_id: str) -> dict:
        job = app.state.simcon_batch_jobs.get(job_id)
        if job is None:
            raise LookupError(f"任务不存在: {job_id}")
        job.stop()
        return job.snapshot()

    def _readings(**kw) -> dict:
        from sim_concentrator.aggregate import collect_readings
        return collect_readings(_store, app.state.simcon_batch_jobs, **kw)

    def _report_buckets(**kw) -> dict:
        from sim_concentrator.aggregate import report_buckets
        return report_buckets(_store, **kw)

    app.state.simcon_batch_create = _batch_create
    app.state.simcon_batch_get = _batch_get
    app.state.simcon_batch_list = _batch_list
    app.state.simcon_batch_stop = _batch_stop
    app.state.simcon_readings = _readings
    app.state.simcon_report_buckets = _report_buckets

    @app.post(f"{prefix}/batch_read")
    async def batch_read(request: BatchReadRequest):
        """创建并发抄表任务（G5）：滑窗调度，回一帧补一发保持在途=最大并发。"""
        try:
            return _batch_create(request.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"并发任务创建失败：{exc}") from exc

    @app.get(f"{prefix}/batch_read")
    async def batch_read_list():
        return _batch_list()

    @app.get(f"{prefix}/batch_read/{{job_id}}")
    async def batch_read_job(job_id: str):
        try:
            return _batch_get(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(f"{prefix}/batch_read/{{job_id}}/stop")
    async def batch_read_stop(job_id: str):
        try:
            return _batch_stop(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(f"{prefix}/readings")
    async def readings(
        source: str = "", result: str = "", since: str = "", limit: int = 1000,
    ):
        """统一抄读数据表格（G4）：并发任务/查询快照/上报抄读合并 + 成功率统计。"""
        return _readings(source=source or None, result=result or None,
                         since=since or None, limit=limit)

    @app.get(f"{prefix}/report_buckets")
    async def report_buckets(limit: int = 500):
        """主动上报分类型计数（G6）：F1-F5 各桶 + 停复电子类 + F230 单列。"""
        return _report_buckets(limit=limit)

    # ---- REQS-0030：并发抄表周期统计 ---------------------------------------
    def _batch_stats(period: str = "") -> dict:
        """把各并发任务的明细行换成"尝试"后按周期聚合（默认 15 分钟）。"""
        from datetime import datetime as _dt
        from sim_concentrator.period_stats import aggregate
        attempts = []
        for snap in (j.snapshot() for j in app.state.simcon_batch_jobs.values()):
            for row in snap.get("rows", []):
                try:
                    end = _dt.fromisoformat(row["ts"]).timestamp()
                except (KeyError, TypeError, ValueError):
                    continue
                elapsed = row.get("elapsed_ms") or 0
                attempts.append({
                    "meter": row.get("meter", ""),
                    "start_epoch": end - elapsed / 1000.0,
                    "end_epoch": end,
                    "status": row.get("status", ""),
                })
        result = aggregate(attempts, period=period)
        result["jobs_count"] = len(app.state.simcon_batch_jobs)
        return result

    @app.get(f"{prefix}/batch/stats")
    async def batch_stats(period: str = ""):
        """并发抄表周期统计：最大并发数/成功率/平均耗时/重复下发（period 如 15m/1h/900）。"""
        return _batch_stats(period=period)

    # ---- REQS-0030：深化应用（档案/在网，临时存储 + Excel 导出） ------------
    from datetime import datetime as _now
    from pathlib import Path as _P
    def _archive_query(start: int, count: int, timeout: float) -> dict:
        from sim_concentrator.deep_app import ArchiveSession, query_archive
        io = _io_live()
        if io is None:
            raise LookupError("串口未打开，请先 open")
        if not hasattr(app.state, "simcon_archive_session"):
            app.state.simcon_archive_session = ArchiveSession()
        result = query_archive(io, start=start, count=count, timeout=timeout,
                               profile=load_profile("anhui"),
                               session=app.state.simcon_archive_session)
        result["session"] = app.state.simcon_archive_session.snapshot()
        return result

    def _archive_snapshot() -> dict:
        sess = getattr(app.state, "simcon_archive_session", None)
        if sess is None:
            return {"fetched_at": None, "nodes": [], "total": 0}
        return sess.snapshot()

    def _archive_export() -> str:
        sess = getattr(app.state, "simcon_archive_session", None)
        if sess is None or not sess.snapshot()["nodes"]:
            raise LookupError("档案为空，请先执行 archive/query")
        from sim_concentrator.deep_app import ArchiveSession
        path = str(_P("data/runtime") / f"archive_{_now.now():%Y%m%d_%H%M%S}.xlsx")
        return sess.export_excel(path)

    def _online_query(timeout: float) -> dict:
        from sim_concentrator.deep_app import query_online
        io = _io_live()
        if io is None:
            raise LookupError("串口未打开，请先 open")
        return query_online(io, timeout=timeout, profile=load_profile("anhui"))

    @app.get(f"{prefix}/archive/query")
    async def archive_query(start: int = 0, count: int = 200, timeout: float = 5.0,
                            start_base: Optional[int] = None):
        """查档案（10H-F2 构帧下发，模块实时获取，临时存储，复位不保存）。

        start_base：从节点起始序号基址（0/1）。仅为显式覆盖时传——
        缺省读全局设置 data/runtime/simcon_settings.json 的 query_start_base。

        现场口径（2026-11-19）：本场模块档案 1 起编号，start=0 会回
        「总数量对、本次应答数量 0」的空壳；start=1 才回出全部明细。
        """
        try:
            if start_base is None:
                from shared.simcon_settings import query_start_base as _base
                start_base = _base()
            start = max(0, int(start) + (1 if int(start_base or 0) == 1 else 0))
            return _archive_query(start, count, timeout)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get(f"{prefix}/archive")
    async def archive_snapshot():
        """当前临时档案快照（前端表格/AI 读取）。"""
        return _archive_snapshot()

    @app.get(f"{prefix}/archive/export.xlsx")
    async def archive_export():
        """导出临时档案为 Excel。"""
        from fastapi.responses import FileResponse
        try:
            path = _archive_export()
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return FileResponse(path, filename=Path(path).name)

    @app.get(f"{prefix}/online")
    async def online_query(timeout: float = 5.0):
        """查在网（10H-F1 网络规模口径）。"""
        try:
            return _online_query(timeout)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ---- REQS-0013：1376.2 收发库查询（快照 + 上报事件） -------------------
    @app.get(f"{prefix}/store/snapshots")
    async def store_snapshots(afn: str = "", fn: str = "", limit: int = 20):
        """查询结果快照列表（临时层）。"""
        store = getattr(app.state, "simcon_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="收发库未启用")
        items = store.list_snapshots(afn=afn or None, fn=fn or None, limit=limit)
        return {"items": items}

    @app.get(prefix + "/store/snapshots/{snapshot_id}")
    async def store_snapshot_items(snapshot_id: int):
        """某快照的明细行。"""
        store = getattr(app.state, "simcon_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="收发库未启用")
        return {"items": store.snapshot_items(int(snapshot_id))}

    @app.get(f"{prefix}/store/events")
    async def store_events(limit: int = 50):
        """06H 主动上报事件（持久层）。"""
        store = getattr(app.state, "simcon_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="收发库未启用")
        return {"items": store.list_report_events(limit=limit)}

    @app.get(f"{prefix}/store/mclt")
    async def store_mclt(limit: int = 100):
        """06H-F230 分钟采集数据上报记录（REQS-0037，持久层，新→旧）。"""
        store = getattr(app.state, "simcon_store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="收发库未启用")
        return {"items": store.list_report_mclt_data(limit=limit)}

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(create_simcon_app(), host="127.0.0.1", port=8781)


if __name__ == "__main__":
    main()
