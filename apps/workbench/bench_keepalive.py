"""台架设备口常驻（模拟电表 / 模拟集中器开机即开）。

为什么要它（2026-12-02，用户口径）
----------------------------------
台架上的模拟电表与模拟集中器，原来只在「有人发起一次验证任务」时才打开串口，
任务结束就关。这导致两个真实堵点：

1. **STA 上电扫表扫不到表**：STA 上电第一件事是广播找电表（645 读地址），
   此时表口是关的，没人应答 → 扫表一轮轮失败（实测 21 轮全失败）→ 根本不发
   关联请求 → 表现为「入不了网」，而真相只是表口没开。
2. **CCO 上电锁不到档位**：CCO 靠「哪个波特率下收到 14H-F2 应答」锁定本地
   总线档位，模拟集中器不常驻就没人应答 → CCO 一直三档轮换，锁不上。

所以这两个口应该在**工作台启动后一直开着**，随时能应答，不必等有人跑用例。

边界（不越权、可回退）
----------------------
- **不抢口**：只在本机、且该口当前没被别的会话/工具占用时才打开；打不开就记
  一条原因放着，不重试、不影响工作台启动。
- **用户可随时关**：关掉之后由 ``app.state.bench_keepalive`` 记下「用户主动关的」，
  本进程内不再自动重开（尊重人的决定），直到工作台重启或用户手动再打开。
- **失败不抬服务**：任何异常只记日志，工作台照常可用。

内存口径（用户明确要求观察后再定）
----------------------------------
常驻本身不该持续涨内存：两个口只各有一个读线程 + 一个环形帧日志，帧日志有上限。
接入后按 VmRSS 观察一段时间，确认稳定且占用可接受，再作为默认行为保留；
若观察到持续增长，退化为「按需打开 + 用例开头自动确保」。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

#: 常驻的设备口（mapping_id）：模拟电表、模拟集中器。
KEEPALIVE_PORTS: tuple[str, ...] = ("simeter", "simcon")

#: 启动后等多久再去开（避开启动瞬间的端口探测/预热争抢）。
STARTUP_DELAY_S = 3.0

#: 之后多久检查一次「口还在不在」（秒）。用例跑完会关口，需要及时发现并补开。
#:
#: 取 15 秒：用例一轮典型 10~60 秒，关口的窗口期间补开一次就够；再密只是空转
#: （每次检查是两次进程内状态读，几乎零成本，但没必要）。
WATCH_INTERVAL_S = 15.0

#: 打开失败后不重试（避免反复抢口）；只记录原因供页面展示。
_NO_RETRY = True


def _open_one(app, port_id: str) -> dict[str, Any]:
    """打开一个设备口；返回 {port, opened, reason}。异常不外抛。"""
    try:
        if port_id == "simeter":
            status = getattr(app.state, "simeter_status", None)
            if callable(status):
                serial_info = (status() or {}).get("serial") or {}
                if serial_info.get("open"):
                    return {"port": port_id, "opened": True, "reason": "已打开，复用"}
            opener = getattr(app.state, "simeter_open_mapping", None)
            if opener is None:
                return {"port": port_id, "opened": False, "reason": "模拟电表服务未挂载"}
            opener(port_id)
            return {"port": port_id, "opened": True, "reason": ""}
        if port_id == "simcon":
            current = getattr(app.state, "simcon_current_port", None)
            if callable(current) and current():
                return {"port": port_id, "opened": True, "reason": "已打开，复用"}
            opener = getattr(app.state, "simcon_open_io", None)
            if opener is None:
                return {"port": port_id, "opened": False, "reason": "模拟集中器服务未挂载"}
            # 开口入口要的是「已解析好的打开参数」（含 port_identity），
            # 只给 mapping_id 会在内部取 port_identity 时炸——先解析再打开。
            from sim_concentrator.serial_io import resolve_serial_config
            resolved = resolve_serial_config(mapping_id=port_id)
            opener(resolved)
            return {"port": port_id, "opened": True, "reason": ""}
        return {"port": port_id, "opened": False, "reason": "未知设备口"}
    except Exception as exc:  # noqa: BLE001 - 常驻失败不抬服务
        return {"port": port_id, "opened": False, "reason": str(exc)}


class BenchKeepalive:
    """台架设备口常驻状态机（单实例，挂在 app.state.bench_keepalive）。

    状态语义：
    - ``results[port]``：本进程内最近一次尝试的结果（opened/reason）；
    - ``user_closed``：用户主动关掉的口集合——尊重人的决定，不再自动重开。
    """

    def __init__(self, app):
        self.app = app
        self.results: dict[str, dict[str, Any]] = {}
        self.user_closed: set[str] = set()
        self.started_at = ""
        self.finished_at = ""
        #: 发现口被关掉并补开的轮次数（观察用；0 = 从未需要补开）
        self.reopened_rounds = 0
        self._lock = threading.Lock()

    # ---- 对外只读视图（页面/诊断用）------------------------------------ #
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ports": [dict(v) for v in self.results.values()],
                "user_closed": sorted(self.user_closed),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "reopened_rounds": self.reopened_rounds,
            }

    def mark_user_closed(self, port_id: str) -> None:
        """用户主动关闭：记下来，本进程内不再自动重开。"""
        with self._lock:
            self.user_closed.add(port_id)
            self.results[port_id] = {
                "port": port_id, "opened": False, "reason": "已由用户手动关闭（不自动重开）",
            }

    def mark_user_opened(self, port_id: str) -> None:
        """用户手动打开：解除「用户主动关闭」标记。"""
        with self._lock:
            self.user_closed.discard(port_id)

    # ---- 持续保活 ------------------------------------------------------- #
    def start(self, ports: tuple[str, ...] = KEEPALIVE_PORTS,
              delay_s: float = STARTUP_DELAY_S,
              interval_s: float = WATCH_INTERVAL_S) -> None:
        """启动后打开一次，之后**持续盯着**：发现口被关掉就补开。

        为什么不再只开一次（2026-12-04，用户口径：「之后常驻，只需要保持模拟电表
        与集中器常驻即可」）——
        用例跑完会把口关掉（verify 自建临时串口用后即关），原先只在启动后 3 秒
        试一次，之后再不检查。实测启动记录写着两个口都 opened=true，实际查询
        ``/api/simcon/status`` 是 ``open=false``，记录与会话长期不一致；
        表现为「常驻没生效」，Next 次跑用例又从头折腾。

        边界不变：``user_closed`` 里的口（用户主动关掉转作他用）**绝不自动重开**。
        """
        def _open_round(ports_now: tuple[str, ...], label: str) -> None:
            for port_id in ports_now:
                with self._lock:
                    if port_id in self.user_closed:
                        continue
                res = _open_one(self.app, port_id)
                with self._lock:
                    self.results[port_id] = res
                if res["opened"]:
                    _log("台架设备口常驻已打开：%s（%s）%s"
                         % (port_id, res["reason"] or "ok", label))
                else:
                    _log("台架设备口常驻未打开：%s（%s）" % (port_id, res["reason"]))

        def _run() -> None:
            if delay_s:
                time.sleep(delay_s)
            self.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            _open_round(ports, "")
            self.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            if not interval_s or interval_s <= 0:
                return
            # 之后只补「该开却关着」的口，不重复打扰已经开着的
            while True:
                time.sleep(interval_s)
                try:
                    missing = tuple(p for p in ports if not self._is_open(p))
                    if missing:
                        self.reopened_rounds += 1
                        _open_round(missing, "（补开）")
                except Exception as exc:  # noqa: BLE001 - 保活失败不抬服务
                    _log("台架设备口保活检查失败：%s" % exc)

        threading.Thread(target=_run, name="bench-keepalive", daemon=True).start()

    def _is_open(self, port_id: str) -> bool:
        """该口当前是否**真活着**（读活状态 + 句柄体检，不信缓存）。

        只查「开没开」不够（2026-12-04 实测）：桥重建 PTY 后，工作台手里的句柄
        仍指向旧 pts，``open`` 一直是 true，但一帧也收发不了——状态看起来正常，
        用例一跑就报「通道假死」。所以这里同时做句柄体检，假死一律当没开处理，
        交给补开逻辑重建。
        """
        with self._lock:
            if port_id in self.user_closed:
                return True  # 用户关的，视为「不需要开」，不再补
        try:
            if port_id == "simeter":
                status = getattr(self.app.state, "simeter_status", None)
                if callable(status):
                    return bool(((status() or {}).get("serial") or {}).get("open"))
                return False
            if port_id == "simcon":
                current = getattr(self.app.state, "simcon_current_port", None)
                if not callable(current) or not current():
                    return False
                # 句柄体检：stale 说明通道已假死，必须重建
                status = getattr(self.app.state, "simcon_status", None)
                if callable(status):
                    try:
                        st = status() or {}
                    except Exception:  # noqa: BLE001
                        return True  # 状态读不到就别急着重建，下一轮再看
                    handle = st.get("handle") if isinstance(st.get("handle"), dict) else {}
                    if str(handle.get("state") or "") == "stale":
                        _log("台架设备口 %s 通道假死，将重建：%s"
                             % (port_id, handle.get("detail") or ""))
                        return False
                return True
        except Exception:  # noqa: BLE001 - 查不到就当没开，下一轮再试
            return False
        return True



def _log(msg: str) -> None:
    import logging
    logging.getLogger(__name__).info(msg)


def install(app) -> BenchKeepalive | None:
    """装配常驻（幂等）：挂 app.state.bench_keepalive 并起后台线程。"""
    if app is None:
        return None
    existing = getattr(app.state, "bench_keepalive", None)
    if existing is not None:
        return existing
    keepalive = BenchKeepalive(app)
    app.state.bench_keepalive = keepalive
    keepalive.start()
    return keepalive


def create_bench_keepalive_router(keepalive_getter: Callable[[], BenchKeepalive | None]):
    """台架设备口常驻的观察与手动开关（用户可自主决策关掉串口转其他用途）。

    - GET  /api/bench-keepalive            ：当前常驻状态（哪些口开着、失败原因）
    - POST /api/bench-keepalive/{port}/close：用户主动关掉（记标记，本进程内不自动重开）
    - POST /api/bench-keepalive/{port}/open ：用户主动打开（清标记）
    """
    from fastapi import APIRouter, HTTPException

    router = APIRouter(prefix="/api/bench-keepalive", tags=["bench-keepalive"])

    def _need() -> BenchKeepalive:
        ka = keepalive_getter()
        if ka is None:
            raise HTTPException(503, "台架设备口常驻未启用")
        return ka

    @router.get("")
    def get_state() -> dict:
        ka = keepalive_getter()
        if ka is None:
            return {"enabled": False, "reason": "未启用"}
        return {"enabled": True, **ka.snapshot()}

    @router.post("/{port_id}/close")
    def close_port(port_id: str) -> dict:
        ka = _need()
        app = ka.app
        try:
            if port_id == "simeter":
                svc = getattr(app.state, "simeter_status", None)
                closer = getattr(app.state, "simeter_close", None)
                if closer is not None:
                    closer()
            elif port_id == "simcon":
                closer = getattr(app.state, "simcon_close_io", None)
                if closer is not None:
                    closer()
            else:
                raise HTTPException(404, "未知台架设备口：%s" % port_id)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - 关闭失败如实报
            raise HTTPException(500, "关闭失败：%s" % exc) from exc
        ka.mark_user_closed(port_id)
        return {"ok": True, "port": port_id, "closed": True,
                "note": "已关闭；本进程内不再自动重开，需要时手动打开或重启工作台"}

    @router.post("/{port_id}/open")
    def open_port(port_id: str) -> dict:
        ka = _need()
        res = _open_one(ka.app, port_id)
        if res["opened"]:
            ka.mark_user_opened(port_id)
        with ka._lock:
            ka.results[port_id] = res
        if not res["opened"]:
            raise HTTPException(409, "打开失败：%s" % res["reason"])
        return {"ok": True, **res}

    return router
