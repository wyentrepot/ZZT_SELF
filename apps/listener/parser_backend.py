"""运行期可重探测的解析后端（侦听台 local → remote → none）。

背景（REQS-0053 之后的现场问题）：解析后端原来只在进程启动时探一次，
探测失败就永久停在 none 档。Windows 侧解析网关起得比工作台晚（或中途掉线
再恢复）时，进程必须重启才能接上——重启会带走串口会话与台架任务。

本模块把「解析后端是谁」变成可刷新的运行期状态：

- **TTL 缓存**：距上次探测超过 ``ttl`` 秒，下一次取用前重新探测一次
  （探测只发一个 ``GET /api/version``，默认 2s 超时）；
- **失败即置脏**：解析调用抛错（网关掉线/DLL 被卸载）立刻标记需要重探，
  下次调用重新判定，不需要等 TTL 到期；
- **状态可读**：``state()`` 给出档位 + 原因码 + 恢复方法，接口与 CLI
  原样展示，不再出现「只看到一堆 None、不知道是档位问题」。

代理协议与 ``ParserService`` 一致（``parse`` / ``parse_summary`` / ``version``），
``LogFileService`` 与各路由无差别使用。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from shared import remote_parser
from shared.parser_service import ParserService


class ParseBackendUnavailable(RuntimeError):
    """当前没有可用解析后端（none 档）；``state`` 带原因码与恢复方法。"""

    def __init__(self, state: dict):
        self.state = dict(state or {})
        reason = self.state.get("reason") or "none"
        detail = self.state.get("detail") or ""
        super().__init__(
            "深度解析不可用（parse_backend=none，原因=%s）%s"
            % (reason, f"：{detail}" if detail else "")
        )


def _default_local_factory():
    """本地 net8.0 DLL：能构造出 ParserService 就算可用（构造即加载）。"""
    from shared.dotnet_parser import DotNetHplcParser, default_dll_relative_path
    from pathlib import Path

    base = Path(__file__).resolve().parent  # apps/listener
    if getattr(__import__("sys"), "frozen", False):  # pragma: no cover - 打包环境
        dll = base / "dll" / default_dll_relative_path()
    else:
        dll = (base.parent.parent / "libs" / "shared" / "dll" / default_dll_relative_path()).resolve()
    return ParserService(DotNetHplcParser(dll))


def _default_remote_factory(url: str):
    remote = remote_parser.RemoteHplcParser(url)
    service = ParserService(remote)
    service._remote_parser = remote  # 持有引用，防止被回收
    return service


class ParserBackend:
    """解析后端门面：按 TTL 重探测，调用方始终面对「当前最好的一档」。"""

    def __init__(self, *, ttl: float = 45.0, none_ttl: float = 10.0,
                 probe_timeout: float = 2.0,
                 clock: Callable[[], float] = time.monotonic,
                 local_factory: Optional[Callable[[], Any]] = None,
                 remote_factory: Optional[Callable[[str], Any]] = None,
                 url_resolver: Optional[Callable[[], Optional[str]]] = None,
                 probe: Optional[Callable[..., dict]] = None):
        self._ttl = float(ttl)
        # none 档用更短的复查周期：网关随时可能起来，探测只有一个 GET，
        # 但也不能每帧都探（建索引 2.7 万帧就是 2.7 万次请求）。
        self._none_ttl = float(none_ttl)
        self._probe_timeout = float(probe_timeout)
        self._clock = clock
        self._local_factory = local_factory or _default_local_factory
        self._remote_factory = remote_factory or _default_remote_factory
        self._url_resolver = url_resolver or remote_parser.resolve_remote_parse_url
        self._probe = probe or remote_parser.probe_remote_parse
        self._lock = threading.RLock()
        self._service = None
        self._backend = None          # None=未探测；"local"/"remote"/"none"
        self._reason = ""
        self._detail = ""
        self._checked = 0.0
        self._dirty = True
        self._last_error = ""

    # -- 探测 --------------------------------------------------------------
    def _probe_now(self) -> None:
        """探测一次并落地结果（local 优先，其次 remote）。"""
        try:
            service = self._local_factory()
            self._service = service
            self._backend = "local"
            self._reason = ""
            self._detail = "本地解析库已加载"
            self._checked = self._clock()
            self._dirty = False
            return
        except Exception:  # noqa: BLE001 - 无本地 DLL 是常态
            pass

        url = (self._url_resolver() or "").strip()
        if not url:
            self._service = None
            self._backend = "none"
            self._reason = remote_parser.PROBE_NOT_CONFIGURED
            self._detail = ("未配置远程解析服务（config/remote_parse.json 或 "
                            "HPLC_REMOTE_PARSE_URL 为空）")
            self._checked = self._clock()
            self._dirty = False
            self._close_remote()
            return
        result = self._probe(url, timeout=self._probe_timeout)
        self._checked = self._clock()
        self._dirty = False
        if result.get("ok"):
            try:
                self._service = self._remote_factory(url)
            except Exception as exc:  # noqa: BLE001
                self._service = None
                self._backend = "none"
                self._reason = "unreachable"
                self._detail = f"网关在线但客户端创建失败：{exc}"
                return
            self._backend = "remote"
            self._reason = ""
            self._detail = "远程解析网关在线"
            return

        self._service = None
        self._backend = "none"
        self._reason = str(result.get("reason") or "unreachable")
        self._detail = str(result.get("detail") or "")
        # 关闭上次的远程客户端，避免连接泄漏
        self._close_remote()

    def _close_remote(self) -> None:
        service = self._service
        remote = getattr(service, "_remote_parser", None) if service is not None else None
        self._service = None
        if remote is not None:
            try:
                remote.close()
            except Exception:  # noqa: BLE001
                pass

    def _ensure(self) -> Optional[Any]:
        """取当前可用 service；未探测/过期/置脏时重探测。"""
        with self._lock:
            if self._dirty or self._backend is None:
                stale = True
            else:
                window = self._none_ttl if self._backend == "none" else self._ttl
                stale = window > 0 and (self._clock() - self._checked) >= window
            if stale:
                self._probe_now()
            return self._service

    # -- 对外状态 ----------------------------------------------------------
    def refresh(self) -> dict:
        """强制重探测并返回最新状态（接口用：网关恢复后立刻生效）。"""
        with self._lock:
            self._dirty = True
            self._probe_now()
            return self.state()

    def invalidate(self, error: str = "") -> None:
        """解析失败后置脏：下次调用重新判定档位。"""
        with self._lock:
            self._dirty = True
            self._last_error = str(error or "")[:200]
            if self._backend == "remote":
                # 网关可能掉线：立刻关客户端，下次走重探测
                self._close_remote()
                self._backend = None

    def state(self) -> dict:
        """当前档位 + 原因 + 恢复方法（按需重探测，保证报的是现状）。"""
        self._ensure()
        with self._lock:
            backend = self._backend or "none"
            return {
                "parse_backend": backend,
                "reason": self._reason,
                "detail": self._detail,
                "checked_at": self._checked,
                "ttl_seconds": self._ttl,
                "none_ttl_seconds": self._none_ttl,
                "remote_url": (self._url_resolver() or "").strip(),
                "how_to_fix": "" if backend != "none" else remote_parser.HOW_TO_FIX,
                "last_error": self._last_error,
            }

    # -- 代理协议 ----------------------------------------------------------
    def _service_or_raise(self) -> Any:
        service = self._ensure()
        if service is None:
            raise ParseBackendUnavailable(self.state())
        return service

    def _call(self, name: str, *args, **kwargs):
        service = self._service_or_raise()
        try:
            return getattr(service, name)(*args, **kwargs)
        except ParseBackendUnavailable:
            raise
        except Exception as exc:
            # 远程档位下的任何解析异常都按「链路可能已坏」处理：置脏 + 原样上抛，
            # 由调用方决定是记 parse_error 还是回 503。
            if getattr(self, "_backend", None) == "remote":
                self.invalidate(f"{name}: {exc}")
            raise

    def parse(self, value):
        return self._call("parse", value)

    def parse_summary(self, value):
        return self._call("parse_summary", value)

    def version(self) -> dict:
        service = self._service_or_raise()
        try:
            return service.version()
        except Exception as exc:  # noqa: BLE001
            self.invalidate(f"version: {exc}")
            raise

    # -- 便利属性 ----------------------------------------------------------
    @property
    def parse_backend(self) -> str:
        return self.state()["parse_backend"]

    def close(self) -> None:
        with self._lock:
            self._close_remote()
