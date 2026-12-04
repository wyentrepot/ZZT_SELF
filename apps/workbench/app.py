"""workbench.app —— 统一 FastAPI 工厂（FR-6 落地，方案①：前端合并 + 后端代理）。

合并策略（ADR-18，替代原"响应重写中间件"方案）：
- listener / module_log 后端包**保持独立**（可各自独立运行，ADR-1/10/13 解耦
  哲学不推翻）。
- workbench 统一后端通过 **ASGI 前缀代理**把子应用挂到
  `/api/listener/*` 与 `/api/module-serial/*`：请求
  `/api/listener/logs/status` → 子应用内部路由 `/api/logs/status`。
  纯后端路径转换，稳定可靠，不再拦截/改写 HTML 响应。
- 前端页面**物理复制**到 workbench/static/pages/{listener,module-serial}/，
  JS 内 `/api/` 统一改为 `/api/listener/`、`/api/module-serial/`；
  静态资源 `/static/` 改为 `/static/pages/{pkg}/`（见 static/pages/）。
- 编排路由（/api/run 等）保持本模块 api.router。

listener 依赖 C# DLL/pythonnet，惰性导入 + 挂载失败降级（页签显示"不可用"，
不拖垮整体，见详细设计 §9 风险表）。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from shared.web_static import NoCacheHTMLStaticFiles

from .api import router as orchestration_router

STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)

# 统一入口端口（详细设计 §3.2：8790）
PORT = 8790


def _self_request_cases(app) -> int:
    """进程内模拟一次 ``GET /api/cases``（真实 ASGI 调用，与真实请求完全同路径）。

    把首查要付的**一次性代价**提前付掉（现场实测 ~190ms，leader 环境 0.6~1.4s）：

    1. 声明装载：endpoint 内调 :meth:`CasesService.bundle`（块领域模块首次导入、
       声明全量校验、OS 页缓存）；
    2. **FastAPI 路由惰性编译**（Starlette 1.x 首次匹配才构建 dependant 与
       pydantic TypeAdapter，`/api/cases` 的响应模型嵌套多层，这块占大头）；
    3. 响应序列化首次路径。

    不写任何数据、不外发网络请求；返回模拟请求的 HTTP 状态码（非 2xx 抛错，
    由调用方记日志降级）。
    """
    import asyncio

    async def _run() -> int:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/cases",
            "raw_path": b"/api/cases",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"127.0.0.1")],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 0),
        }
        status = 0

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])

        await app(scope, receive, send)
        return status

    status = asyncio.run(_run())
    if not 200 <= status < 300:
        raise RuntimeError("预热请求返回 HTTP %d" % status)
    return status


def _spawn_cases_warmup(app) -> None:
    """启动完成即后台预热用例清单装载（消除页面首开冷启动卡顿）。

    工作台频繁重启，用户首开常撞冷启动，故把 ``GET /api/cases`` 的完整路径
    在启动时**后台**跑一遍：

    - **复用位**：走的就是 §4.7 挂进 ``app.state.cases_service`` 的那个
      CasesService、同一套路由与端点（进程内 ASGI 自请求，见
      :func:`_self_request_cases`）——不另建服务、不另建缓存、不加锁；
      bundle() 本身按次装载（改 JSON 立即生效），预热只把「进程级一次性代价」
      （模块导入、路由惰性编译、页缓存）提前付掉；
    - **不阻塞启动**：daemon 线程，uvicorn 的 lifespan startup 阶段立即返回；
    - **失败降级 = 现状**：异常只记 WARNING，用户首查照旧走冷装载。
    """
    if app is None or getattr(app.state, "cases_service", None) is None:
        return  # 装配被替换/降级时安静跳过

    def _warm() -> None:
        started = time.perf_counter()
        try:
            _self_request_cases(app)
        except Exception as exc:  # noqa: BLE001 - 预热失败不抬服务
            logger.warning("用例声明预热失败（首查照旧冷装载）：%s", exc)
        else:
            logger.info(
                "用例声明预热完成（%.0f ms）", (time.perf_counter() - started) * 1000,
            )

    threading.Thread(target=_warm, name="cases-warmup", daemon=True).start()


def _workbench_static_dir() -> Path:
    """workbench 自身 static 数据目录。

    frozen：PyInstaller 将 apps/workbench/static 打进 _internal/static；
    源码：apps/workbench/static（__file__ 真实路径）。
    """
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "static"  # type: ignore[attr-defined]
    return STATIC_DIR


def _subapp_static_dir(pkg: str) -> Path:
    """子应用 static 数据目录（打包时打进 _internal/{pkg}/static）。"""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / pkg / "static"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent / pkg / "static"


def _prepare_subapp_static(subapp_module) -> None:
    """frozen 下修正子应用模块的 STATIC_DIR，指向其独立 static 数据目录。

    子应用独立 exe 时 static 平铺 _MEIPASS/static；被 workbench 挂载后
    _MEIPASS/static 已被 workbench 占用（同名冲突），故指向 {pkg}/static。
    源码模式 STATIC_DIR 本就指向包内 static，无需修改。
    """
    if not getattr(sys, "frozen", False):
        return
    pkg = subapp_module.__name__.split(".")[0]
    subapp_module.STATIC_DIR = _subapp_static_dir(pkg)


class SimconAIService:
    """AI 控制面 ↔ 模拟集中器执行核心的进程内桥（层间不走 HTTP 回调）。

    包装 module_log 子应用提升上来的 simcon 访问器；串口占用等 RuntimeError
    统一译成 SessionBusy（AI 路由映射 409），其余异常原样上抛。
    """

    def __init__(self, *, run_verify, run_step, frames, session, open_session, close_io,
                 store_snapshots=None, store_snapshot_items=None, store_events=None):
        self._run_verify = run_verify
        self._run_step = run_step
        self._frames = frames
        self._session = session
        self._open_session = open_session
        self._close_io = close_io
        self._store_snapshots = store_snapshots
        self._store_snapshot_items = store_snapshot_items
        self._store_events = store_events

    def _store_call(self, accessor, *args, **kwargs) -> dict:
        """1376.2 收发库只读查询统一出口：缺访问器/库未启用 → SourceUnavailable(503)。"""
        from .ai_operations import SourceUnavailable
        if accessor is None:
            raise SourceUnavailable("1376.2 收发库未启用（未装配）")
        try:
            return accessor(*args, **kwargs)
        except LookupError as exc:
            raise SourceUnavailable(str(exc)) from exc

    def verify(self, task: dict) -> dict:
        return self._run_verify(task)

    def step(self, payload: dict) -> dict:
        from .ai_operations import SessionBusy
        try:
            return self._run_step(payload)
        except RuntimeError as exc:
            raise SessionBusy(str(exc)) from exc

    def open(self, spec: dict | None = None) -> dict:
        from .ai_operations import SessionBusy
        try:
            return self._open_session(spec)
        except RuntimeError as exc:
            raise SessionBusy(str(exc)) from exc

    def close(self) -> dict:
        self._close_io()
        return {"open": False}

    def frames(self, **filters) -> dict:
        return self._frames(**filters)

    def session(self) -> dict:
        return self._session()

    def store_snapshots(self, *, afn: str | None = None, fn: str | None = None,
                        limit: int = 20) -> dict:
        return self._store_call(self._store_snapshots, afn=afn, fn=fn, limit=limit)

    def store_snapshot_items(self, snapshot_id: int) -> dict:
        return self._store_call(self._store_snapshot_items, snapshot_id)

    def store_events(self, *, limit: int = 50) -> dict:
        return self._store_call(self._store_events, limit=limit)


class _PrefixProxy:
    """ASGI 前缀代理：把 {api_prefix}{sub_path} 转发给子应用。

    Starlette 6.x mount 设置 scope["root_path"]=挂载前缀，但 path 不剥离，
    子应用 FastAPI 用 path - root_path 匹配路由。本代理主动剥掉
    api_prefix 并把 root_path 清空，使子应用收到与独立运行一致的
    path（/api/...），其内部路由原样命中。
    例：请求 /api/module-serial/fs/list → 代理剥前缀 → 子应用收到
    /api/fs/list（200）。
    """

    def __init__(self, sub_app, api_prefix: str, sub_root: str):
        self.sub_app = sub_app
        self.api_prefix = api_prefix
        self.sub_root = sub_root

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.sub_app(scope, receive, send)
            return
        path = scope.get("path", "")
        prefix = self.api_prefix
        if path == prefix or path.startswith(prefix + "/"):
            new_path = self.sub_root + path[len(prefix):]  # /api + 剩余
            scope = dict(scope)
            scope["path"] = new_path
            scope["raw_path"] = new_path.encode("utf-8")
            scope["root_path"] = ""
        await self.sub_app(scope, receive, send)


def _mount_proxied(app: FastAPI, name: str, sub_app, api_prefix: str, sub_root: str = "/api") -> None:
    """把子应用以 ASGI 前缀代理挂到 app（{api_prefix}/* → 子应用 {sub_root}/*）。

    sub_root 默认 "/api"：适用于子应用路由无业务前缀（如 listener 的 /api/*）。
    对自带完整前缀的子应用（如 module_log 的 /api/module-serial/*），
    传 sub_root=api_prefix 以透传，避免代理剥前缀导致 404。
    """
    proxy = _PrefixProxy(sub_app, api_prefix, sub_root)
    app.mount(api_prefix, proxy, name=f"proxy-{name}")


def create_workbench_app(
    listener_factory=None,
    module_log_factory=None,
    simcon_factory=None,
    simeter_factory=None,
    mount_listener: bool = True,
    ai_control_service=None,
    ai_auth_store=None,
    ai_admin_key: str | None = None,
    ai_storage_dir: Path | str | None = None,
) -> FastAPI:
    """创建统一工作台应用。

    参数可注入替代工厂（测试用）；listener 挂载失败自动降级（mount_listener=False）。
    simcon_factory：REQS-0023 起 simcon 拆为平级子应用，测试可注入假实现隔离依赖。
    """

    async def _lifespan(app: FastAPI):
        # startup：后台预热用例清单装载（§4.8，不阻塞监听；失败只记日志）。
        # shutdown：无需清理（warmup 是 daemon 线程，随进程退出）。
        _spawn_cases_warmup(app)
        # 台架设备口常驻（2026-12-02）：模拟电表/模拟集中器开机即开，
        # 让 STA 上电就能扫到表、CCO 上电就能锁档位。后台线程，失败只记日志。
        from .bench_keepalive import install as _install_keepalive
        _install_keepalive(app)
        # 日志保留（2026-12-04）：各类日志只增不减，按目录 500MB 上限从最老删起。
        # 后台线程，启动后延迟跑一次，之后定期复查；失败只记日志。
        from .log_retention import install as _install_log_retention
        _install_log_retention(app)
        yield

    app = FastAPI(
        title="AI 闭环研发验证工作台",
        description="统一集成程序：侦听台 / 模块日志 / 模拟集中器 / 验证工作台",
        version="0.1.0",
        lifespan=_lifespan,
    )
    # 统一工作台内的所有后端串口服务使用同一资源登记表。UI/AI 不持有
    # 物理句柄，只读取这些服务暴露的状态、日志和索引。
    from shared.serial_resources import SerialResourceRegistry

    app.state.serial_resource_registry = SerialResourceRegistry()

    # D-04 统一错误响应（code/message/details/request_id + 兼容 detail）
    from .errors import register_error_handlers

    register_error_handlers(app)

    _ml_sub = None
    _listener_sub = None
    _sub = None  # listener 挂载失败时 AI 控制面注入仍需该名字可安全访问

    # ---- 1. 挂载 module_log（含内部 simcon 子应用）----
    try:
        if module_log_factory is None:
            import module_log.app as _ml_mod

            _prepare_subapp_static(_ml_mod)
            module_log_factory = _ml_mod.create_app
            _ml_sub = module_log_factory(
                resource_registry=app.state.serial_resource_registry,
            )
        else:
            _ml_sub = module_log_factory()
        _mount_proxied(app, "module-serial", _ml_sub, "/api/module-serial", sub_root="/api/module-serial")
        # module_log 子应用还自带 /api/fs、/api/loghooks 路由；统一工作台下按
        # 透传模式补齐这两组前缀，使 module-serial 页面的 fs/loghooks 请求
        # 在 iframe 内可达。（simcon 已拆为平级子应用，见下方独立挂载段。）
        _mount_proxied(app, "module-serial-fs", _ml_sub, "/api/fs", sub_root="/api/fs")
        _mount_proxied(app, "module-serial-loghooks", _ml_sub, "/api/loghooks", sub_root="/api/loghooks")
        app.state.module_serial_service = getattr(
            getattr(_ml_sub, "state", None), "module_serial_service", None,
        )
        module_service = app.state.module_serial_service
        set_registry = getattr(module_service, "set_resource_registry", None)
        if callable(set_registry):
            set_registry(app.state.serial_resource_registry)
        if getattr(_ml_sub, "state", None) is not None:
            _ml_sub.state.serial_resource_registry = app.state.serial_resource_registry
        app.state.module_log_mounted = True
    except Exception as exc:  # pragma: no cover - 依赖缺失降级
        app.state.module_log_mounted = False
        app.state.module_log_error = str(exc)

    # ---- 2. 挂载 listener（依赖 C# DLL，失败降级）----
    if mount_listener:
        try:
            if listener_factory is None:
                import listener.app as _ls_app

                _prepare_subapp_static(_ls_app)
                _sub = _ls_app.create_app(
                    _ls_app.parser_service,
                    _ls_app.log_file_service,
                    _ls_app.serial_capture_service,
                )
            else:
                _sub = listener_factory()
            _listener_sub = _sub
            _mount_proxied(app, "listener", _sub, "/api/listener")
            app.state.listener_service = getattr(
                getattr(_sub, "state", None), "serial_service", None,
            )
            listener_service = app.state.listener_service
            set_registry = getattr(listener_service, "set_resource_registry", None)
            if callable(set_registry):
                set_registry(app.state.serial_resource_registry)
            if getattr(_sub, "state", None) is not None:
                _sub.state.serial_resource_registry = app.state.serial_resource_registry
            app.state.listener_log_service = getattr(
                getattr(_sub, "state", None), "log_service", None,
            )
            app.state.listener_mounted = True
        except Exception as exc:  # pragma: no cover
            app.state.listener_mounted = False
            app.state.listener_error = str(exc)
    else:
        app.state.listener_mounted = False

    # ---- 2.5 挂载 simcon（模拟集中器，拆为平级子应用，REQS-0023）----
    # 独立 try/except 降级：module_log 挂载失败不再连带 simcon 不可用。
    _simcon_sub = None
    try:
        if simcon_factory is None:
            from sim_concentrator.api import create_simcon_app
            _simcon_sub = create_simcon_app(
                prefix="", resource_registry=app.state.serial_resource_registry,
            )
        else:
            _simcon_sub = simcon_factory()
        app.mount("/api/simcon", _simcon_sub, name="simcon")
        app.state.simcon_mounted = True
    except Exception as exc:  # pragma: no cover - 依赖缺失降级
        app.state.simcon_mounted = False
        app.state.simcon_error = str(exc)

    # ---- 2.6 挂载 simeter（模拟电表，平级子应用，REQS-0035 实机联调）----
    # 底座口（侦听台映射）由工作台统一接管：经共享资源注册表防双开，
    # mapping_id 经串口目录（config/serial_ports.json）解析；独立 try/except 降级。
    _simeter_sub = None
    try:
        if simeter_factory is None:
            from sim_meter.api import create_simeter_app

            def _simeter_resolver(*, mapping_id=None, port=None,
                                  baudrate=None, bytesize=None, parity=None,
                                  stopbits=None):
                from sim_concentrator.serial_io import resolve_serial_config

                if not mapping_id and not str(port or "").strip():
                    raise ValueError(
                        "模拟电表必须指定 mapping_id（如 listener）或 port")
                return resolve_serial_config(
                    port, mapping_id=mapping_id, baudrate=baudrate,
                    bytesize=bytesize, parity=parity, stopbits=stopbits)

            _simeter_sub = create_simeter_app(
                prefix="",
                resource_registry=app.state.serial_resource_registry,
                port_resolver=_simeter_resolver,
            )
        else:
            _simeter_sub = simeter_factory()
        app.mount("/api/simeter", _simeter_sub, name="simeter")
        app.state.simeter_mounted = True

        # 台架设备口常驻用（2026-12-02）：模拟电表开机即开，供 STA 上电扫表。
        _svc = getattr(getattr(_simeter_sub, "state", None), "simeter_service", None)
        if _svc is not None:
            def _simeter_status() -> dict:
                return _svc.status()

            def _simeter_open_mapping(mapping_id: str) -> dict:
                from sim_meter.api import OpenSpec
                return _svc.open(OpenSpec(mapping_id=mapping_id, parity="N"))

            def _simeter_close() -> dict:
                return _svc.close()

            app.state.simeter_status = _simeter_status
            app.state.simeter_open_mapping = _simeter_open_mapping
            app.state.simeter_close = _simeter_close
    except Exception as exc:  # pragma: no cover - 依赖缺失降级
        app.state.simeter_mounted = False
        app.state.simeter_error = str(exc)

    # ---- 3. AI 控制面：仅复用已挂载的后端服务，不经 HTTP 回调 ----
    from .ai_api import create_ai_router
    from .ai_auth import AuthorizationStore
    from .ai_operations import AIControlService
    from .ai_store import OperationStore
    from .ai_v2_api import create_ai_v2_router

    configured_storage_dir = ai_storage_dir or os.environ.get("WORKBENCH_AI_STORAGE_DIR")
    storage_dir = Path(configured_storage_dir) if configured_storage_dir else (
        (Path(sys.executable).resolve().parent / "runtime" / "ai-control")
        if getattr(sys, "frozen", False)
        else (Path(__file__).resolve().parent / "runtime" / "ai-control")
    )
    app.state.ai_auth_store = ai_auth_store or AuthorizationStore(
        storage_path=storage_dir / "grants.json",
    )
    # 模拟集中器 AI 桥：进程内包装 simcon 执行核心（缺失则 AI simcon 接口 503）
    _simcon_accessors = {
        name: getattr(getattr(_simcon_sub, "state", None), name, None)
        for name in ("simcon_run_verify", "simcon_run_step", "simcon_frames",
                     "simcon_session", "simcon_open", "simcon_close_io")
    }
    # REQS-0018：1376.2 收发库只读查询访问器（与核心访问器解耦——库缺失不影响 verify/frames）。
    _simcon_store_accessors = {
        name: getattr(getattr(_simcon_sub, "state", None), name, None)
        for name in ("simcon_store_snapshots", "simcon_store_snapshot_items",
                     "simcon_store_events")
    }
    simcon_service = SimconAIService(
        run_verify=_simcon_accessors["simcon_run_verify"],
        run_step=_simcon_accessors["simcon_run_step"],
        frames=_simcon_accessors["simcon_frames"],
        session=_simcon_accessors["simcon_session"],
        open_session=_simcon_accessors["simcon_open"],
        close_io=_simcon_accessors["simcon_close_io"],
        store_snapshots=_simcon_store_accessors["simcon_store_snapshots"],
        store_snapshot_items=_simcon_store_accessors["simcon_store_snapshot_items"],
        store_events=_simcon_store_accessors["simcon_store_events"],
    ) if all(_simcon_accessors.values()) else None

    class SimeterAIService:
        """AI 控制面 ↔ 模拟电表服务的进程内桥（只读观察，REQS-0035）。

        包装挂载子应用 state 上的 SimMeterService；写操作（open/close/
        config 等）不经 AI 平面，由 call_examples 引导直连 /api/simeter/*。
        """

        def __init__(self, svc):
            self._svc = svc

        def status(self) -> dict:
            return self._svc.status()

        def frames(self, **filters) -> dict:
            journal = self._svc.journal
            if journal is None:
                return {"session": None, "entries": []}
            info = journal.info()
            clean = {k: v for k, v in filters.items()
                     if k in ("dir", "after_seq", "limit", "session_id")
                     and v is not None}
            if clean.get("session_id") and clean["session_id"] != info.get("session_id"):
                return {"session": info, "entries": []}
            entries = journal.entries(direction=clean.get("dir"),
                                      after_seq=int(clean.get("after_seq") or 0),
                                      limit=int(clean.get("limit") or 200))
            return {"session": info, "entries": entries}

    _simeter_ai_service = None
    _simeter_svc = getattr(getattr(_simeter_sub, "state", None), "simeter_service", None)
    if _simeter_svc is not None:
        _simeter_ai_service = SimeterAIService(_simeter_svc)

    app.state.ai_control_service = ai_control_service or AIControlService(
        module_service=getattr(app.state, "module_serial_service", None),
        listener_service=getattr(app.state, "listener_service", None),
        log_service=getattr(app.state, "listener_log_service", None),
        resource_registry=app.state.serial_resource_registry,
        simcon_service=simcon_service,
        simeter_service=_simeter_ai_service,
        # 侦听台通信流追踪执行核心（需求 0009）：0008 层间进程内注入模式
        trace_service=getattr(getattr(_sub, "state", None), "trace_service", None),
        store=OperationStore(storage_path=storage_dir / "operations.json"),
    )
    app.state.ai_admin_key_configured = bool(ai_admin_key or os.environ.get("WORKBENCH_AI_ADMIN_KEY"))
    app.include_router(create_ai_router(
        app.state.ai_control_service, app.state.ai_auth_store,
        admin_key=ai_admin_key or os.environ.get("WORKBENCH_AI_ADMIN_KEY"),
    ))
    local_full_value = os.environ.get("WORKBENCH_LOCAL_FULL_ACCESS", "").strip().lower()
    app.state.ai_local_full_access = local_full_value in {"1", "true", "yes", "on"}
    app.include_router(create_ai_v2_router(
        app.state.ai_control_service, app.state.ai_auth_store,
        local_full_enabled=app.state.ai_local_full_access,
    ))

    # ---- 3.5 串口 Profile（P4）：GET/PUT 只保存 + POST apply 一键应用 ----
    from .serial_profile_api import _profile_runtime_dir as _prof_dir
    from shared.serial_profile import SerialProfileStore as _ProfileStore
    from .serial_profile_api import create_serial_profile_router
    from .serial_profile_applier import SerialProfileApplier, SimconProfileAdapter

    _profile_store = _ProfileStore(runtime_dir=_prof_dir())
    _simcon_open = getattr(getattr(_simcon_sub, "state", None), "simcon_open_io", None)
    _simcon_close = getattr(getattr(_simcon_sub, "state", None), "simcon_close_io", None)
    _simcon_current_port = getattr(
        getattr(_simcon_sub, "state", None), "simcon_current_port", None)
    # 台架设备口常驻用（2026-12-02）：把 simcon 的开/关/当前口转出到工作台 state，
    # 常驻与手动开关都从这里取，不另建一套串口逻辑。
    app.state.simcon_open_io = _simcon_open
    app.state.simcon_close_io = _simcon_close
    app.state.simcon_current_port = _simcon_current_port
    # 句柄体检（2026-12-04）：常驻要判「通道还活着吗」，不能只看 open——
    # 桥重建 PTY 后句柄可能仍指旧 pts，open 恒 true 但收发不了。
    app.state.simcon_status = getattr(
        getattr(_simcon_sub, "state", None), "simcon_handle_status", None)
    _simcon_adapter = None
    if _simcon_open is not None and _simcon_close is not None:
        try:
            from sim_concentrator.serial_io import resolve_serial_config
            _simcon_adapter = SimconProfileAdapter(
                open_io=_simcon_open, close_io=_simcon_close,
                resolve=resolve_serial_config,
                current_port=_simcon_current_port,
            )
        except Exception:  # noqa: BLE001 - 依赖缺失则 simcon 槽跳过
            _simcon_adapter = None
    app.state.serial_profile_store = _profile_store
    app.state.serial_profile_applier = SerialProfileApplier(
        module_service=getattr(app.state, "module_serial_service", None),
        listener_service=getattr(app.state, "listener_service", None),
        simcon_service=_simcon_adapter,
        profile_store=_profile_store,
    )
    app.include_router(create_serial_profile_router(
        profile_store=_profile_store,
        applier=app.state.serial_profile_applier,
    ))

    # ---- 3.6 串口角色标签（P6b）：GET/PUT 运行时标签，纯展示不占串口 ----
    from .serial_tags_api import create_serial_tags_router as _create_serial_tags_router
    from shared.serial_tags import SerialTagStore as _TagStore

    _tag_store = _TagStore(runtime_dir=_prof_dir())
    _port_provider = getattr(
        getattr(app.state, "module_serial_service", None),
        "list_available_port_details", None,
    )
    app.state.serial_tags_store = _tag_store
    # 启动即读取上次保存的角色标签（不自动开串口；后续各页面端口枚举每次都会
    # 重新读取本文件，标签变更即时生效，无需重启）。
    _tag_store.load()
    app.include_router(_create_serial_tags_router(
        store=_tag_store,
        port_details_provider=_port_provider,
    ))

    # ---- 3.7 串口桥状态/验证（Python Windows<->WSL 通道，只读 + 可打开验证）----
    from .serial_bridge_api import create_serial_bridge_router

    app.include_router(create_serial_bridge_router(
        resource_registry=app.state.serial_resource_registry,
    ))

    # ---- 3.8 模拟电表串口配置（换线/换口不用再手改两个文件，2026-12-02）----
    from .simeter_port_api import create_simeter_port_router

    app.include_router(create_simeter_port_router())

    # ---- 3.9 台架设备口常驻：观察与手动开关（用户可自主关掉串口转其他用途）----
    from .bench_keepalive import create_bench_keepalive_router

    app.include_router(create_bench_keepalive_router(
        lambda: getattr(app.state, "bench_keepalive", None),
    ))

    # ---- 3.10 日志保留：查看上限与最近一轮清理结果，可手动触发 ----
    from .log_retention import create_log_retention_router

    app.include_router(create_log_retention_router(
        lambda: getattr(app.state, "log_retention", None),
    ))

    # ---- 4. 编排路由 ----
    app.include_router(orchestration_router)

    # ---- 4.5 协议字典只读端点（reqs/0010 P1）----
    from .dict_api import router as dict_router
    app.include_router(dict_router)

    # ---- 4.6 用例自动测试（autotest/ 框架的 UI 门面，subprocess 同源 runner CLI）----
    from .autotest_api import create_autotest_router
    app.include_router(create_autotest_router(storage_dir=storage_dir))

    # ---- 4.7 用例库 / 方案 / 台架快照 / 黑盒运行（REQS-0042 §3.6 API-1..4）----
    # 紧跟 autotest 之后挂载：同一套「台架独占」口径（单并发 job、冲突 409）。
    # 结果落 <storage_dir>/case_runs/<run_id>/result.json；工作台地址不写死
    # （body.base_url > WORKBENCH_BASE > 本次请求 origin）。
    from .cases_api import create_cases_router
    _cases_router = create_cases_router(storage_dir=storage_dir)
    app.include_router(_cases_router)
    # 服务体挂到 app.state（§4.8 预热的复用位；路由对象上也有同一实例）
    app.state.cases_service = getattr(_cases_router, "cases_service", None)

    # ---- 4.8 用例声明启动预热 ----
    # 实际动作在模块级 _spawn_cases_warmup()；这里由 lifespan 的 startup 阶段
    # 调用（见 create_workbench_app 开头的 _lifespan），取的正是上面这个
    # CasesService 实例——与 GET /api/cases 同路径，不引入第二套装载。

    # ---- 4. 静态外壳（页签式 SPA）----
    _wb_static = _workbench_static_dir()
    if _wb_static.exists():
        app.mount("/static", NoCacheHTMLStaticFiles(directory=_wb_static), name="static")

    @app.get("/")
    async def index():
        from fastapi.responses import FileResponse

        idx = _wb_static / "index.html"
        if idx.exists():
            # 外壳 HTML 必须每次回源：被浏览器缓存住会继续引用旧的 ?v= 资源，
            # 改了 app.js/index.html 却“看着没生效”（2026-11-19 现场）。
            return FileResponse(idx, headers={"Cache-Control": "no-cache, must-revalidate"})
        return {"app": "workbench", "static": "missing"}

    @app.get("/api/platform-version")
    async def platform_version():
        return {
            "app": "workbench",
            "version": "0.1.0",
            "module_log_mounted": getattr(app.state, "module_log_mounted", False),
            "listener_mounted": getattr(app.state, "listener_mounted", False),
        }

    @app.post("/api/shutdown")
    async def shutdown_service():
        """关闭服务：触发 uvicorn graceful 停机，进程退出、不再后台驻留。"""
        # uvicorn.run() 安装了 SIGINT/SIGTERM 处理器；向自身发信号即触发 graceful 关闭。
        import os
        import signal

        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:  # pragma: no cover - 兜底尝试 SIGINT
            try:
                os.kill(os.getpid(), signal.SIGINT)
            except Exception:
                return {"ok": False, "detail": "无法请求关闭"}
        return {"ok": True, "detail": "服务关闭中"}

    return app


# ---------- 模块级装配（供 uvicorn "workbench.app:app" / PyInstaller 引用）----------
# WORKBENCH_SKIP_DEFAULT_APP=1 时跳过全量默认构建（供 OpenAPI 校验等工具脚本
# 惰性自建 app 用）；不设置该变量时行为与原先完全一致（导入即装配）。
app: Optional[FastAPI] = None
if os.environ.get("WORKBENCH_SKIP_DEFAULT_APP") != "1":
    app = create_workbench_app()


def get_app() -> FastAPI:
    """返回默认 app 单例；被跳过时首次调用再构建（工具脚本路径）。"""
    global app
    if app is None:
        app = create_workbench_app()
    return app
