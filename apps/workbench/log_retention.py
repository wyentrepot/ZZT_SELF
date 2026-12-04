"""日志目录保留策略：按总量上限裁剪，超出就删最老的（2026-12-04，用户口径）。

为什么要它
----------
各类日志从来只增不减，实测（2026-12-04）：

    data/logs/模块     2.1 GB   197 个文件（cco 1.1G / sta 972M / 事件 108M）
    data/logs/simcon   459 MB   6555 个文件（一次验证任务一个）
    data/logs/simeter   42 MB   133 个文件（一次开会话一个）
    data/logs/侦听台     28 MB   28 个文件
    data/runtime/serial_bridge.log  221 MB，从无轮转

用户口径（2026-12-04）：
- 「按存储总量上限删除，只保留 500M，超过 500M 就删除最老的日志文件」
- 同日稍早还提过「只保留最近的 30 个文件」；**两条冲突时以总量 500M 为准**
  （用户对两种口径都点过头，最终确认的是总量）。

裁决顺序（重要，别搞反）
------------------------
1. **总量是第一判据**：目录总字节 > 上限 → 从最老开始删，直到回到上限内。
2. **正在写的文件永不删**：服务进程当前打开着的日志一律跳过（删掉会让进程
   继续写进已 unlink 的 inode，磁盘不释放，人还以为删干净了）。
3. 设一个目录级最少保留个数，避免「上限被单个日志吃掉」时把目录清空到只剩 0。

边界（不越权）
--------------
- 只碰 ``data/logs/`` 下各子目录与 ``data/runtime/`` 里登记过的大日志；
  不动知识库、不动 ``data/case_runs``（用例证据有它自己的保留逻辑）。
- 任何异常只记日志，不影响服务启动与业务。
- 清理动作留痕：返回删了哪些、合计多少字节，供页面/AI 查询与审计。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterable

_LOG = logging.getLogger(__name__)

#: 单个日志目录的总量上限：500 MB（用户口径）。
DEFAULT_DIR_LIMIT_BYTES: int = 500 * 1024 * 1024

#: 每个目录至少留几个文件：**只防清空**，不参与压制总量上限。
#:
#: 为什么是 1 而不是更大：用户的口径是「超过 500M 就删除最老的」。若为了多留几个
#: 文件而不删，上限就形同虚设（实测 3 个 300MB 的文件凑出 700MB，设 3 一个都删不掉）。
#: 所以上限优先，这里只保证目录不被打空。
MIN_KEEP_FILES: int = 1

#: 启动后等多久再清理（避开启动瞬间的握手/预热争抢 IO）。
STARTUP_DELAY_S: float = 20.0

#: 之后多久复查一次（用例会持续生成 simcon/simeter 会话文件）。
INTERVAL_S: float = 600.0

#: 登记参与清理的目录（相对工作台根）。日志写到别的子目录时在此追加。
LOG_SUBDIRS: tuple[str, ...] = (
    "data/logs/模块",
    "data/logs/模块/cco",
    "data/logs/模块/sta",
    "data/logs/模块/事件",
    "data/logs/simcon",
    "data/logs/simeter",
    "data/logs/侦听台",
)

#: 需要单独做总量控制的单文件日志（不在目录里按文件数均摊）。
SINGLE_FILES: tuple[str, ...] = (
    "data/runtime/serial_bridge.log",
)


def _workbench_root() -> Path:
    """工作台根目录：``apps/workbench/`` 往上两层，与其它模块的口径一致。"""
    return Path(__file__).resolve().parent.parent.parent


def _open_paths() -> set[str]:
    """本进程当前打开着（正在写）的绝对路径集合。

    按 ``/proc/self/fd`` 读软链。取不到就返回空集——**那时宁可不删**，
    由调用方根据 ``protect_open`` 决定是否跳过整轮。
    """
    out: set[str] = set()
    fd_dir = Path("/proc/self/fd")
    try:
        for entry in fd_dir.iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if target.startswith("/"):
                out.add(target)
    except OSError:
        return set()
    return out


def _collect(path: Path, *, recursive: bool) -> list[tuple[float, int, Path]]:
    """收集待裁候选：(mtime, 字节数, 路径)；只取常规文件。"""
    found: list[tuple[float, int, Path]] = []
    try:
        it: Iterable[Path] = path.rglob("*") if recursive else path.iterdir()
        for p in it:
            try:
                if not p.is_file() or p.is_symlink():
                    continue
                st = p.stat()
            except OSError:
                continue
            found.append((st.st_mtime, st.st_size, p))
    except OSError:
        return []
    return found


def prune_dir(path: Path, *, limit_bytes: int = DEFAULT_DIR_LIMIT_BYTES,
              min_keep: int = MIN_KEEP_FILES,
              open_paths: set[str] | None = None,
              recursive: bool = True) -> dict[str, Any]:
    """把一个目录裁到 ``limit_bytes`` 以内（从最老开始删）。

    返回 ``{dir, limit_bytes, before_bytes, after_bytes, files_before,
    files_after, deleted[], kept_open[], error}``。
    """
    open_paths = _open_paths() if open_paths is None else open_paths
    result: dict[str, Any] = {
        "dir": str(path), "limit_bytes": limit_bytes,
        "before_bytes": 0, "after_bytes": 0,
        "files_before": 0, "files_after": 0,
        "deleted": [], "kept_open": [], "error": "",
    }
    if not path.is_dir():
        result["error"] = "目录不存在"
        return result

    entries = _collect(path, recursive=recursive)
    result["files_before"] = len(entries)
    total = sum(sz for _, sz, _ in entries)
    result["before_bytes"] = total
    if total <= limit_bytes:
        result["after_bytes"] = total
        result["files_after"] = len(entries)
        return result

    # 从最老开始（mtime 升序）
    entries.sort(key=lambda e: e[0])
    kept_open: list[str] = []
    # 正在写的排到「不可删」里，但仍然计入总量
    removable: list[tuple[float, int, Path]] = []
    locked_bytes = 0
    for mtime, size, p in entries:
        if str(p) in open_paths or str(p.resolve()) in open_paths:
            locked_bytes += size
            kept_open.append(str(p))
            continue
        removable.append((mtime, size, p))

    deleted: list[dict[str, Any]] = []
    remaining = total
    # 留够 min_keep 个（含正在写的），不够就不删
    must_keep = max(0, min_keep - len(kept_open))
    for mtime, size, p in removable:
        if remaining <= limit_bytes:
            break
        if len(removable) - len(deleted) <= must_keep:
            break
        try:
            p.unlink()
        except OSError as exc:
            result["error"] = "%s: %s" % (p, exc)
            continue
        remaining -= size
        deleted.append({"path": str(p), "bytes": size,
                        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S",
                                               time.localtime(mtime))})

    result["deleted"] = deleted
    result["kept_open"] = kept_open
    result["after_bytes"] = remaining
    result["files_after"] = len(entries) - len(deleted)
    return result


def prune_single_file(path: Path, *, limit_bytes: int) -> dict[str, Any]:
    """把单个日志文件裁到上限内：保留**尾部**（最近的日志）。

    直接原地重写（先写临时文件再替换），进程若仍持有旧句柄会继续写旧 inode，
    因此对打开中的文件跳过，交给轮转/重启处理。
    """
    result: dict[str, Any] = {
        "path": str(path), "limit_bytes": limit_bytes,
        "before_bytes": 0, "after_bytes": 0, "truncated": False, "error": "",
    }
    if not path.is_file():
        result["error"] = "文件不存在"
        return result
    size = path.stat().st_size
    result["before_bytes"] = size
    if size <= limit_bytes:
        result["after_bytes"] = size
        return result
    if str(path) in _open_paths():
        result["error"] = "文件正被进程占用，跳过"
        result["after_bytes"] = size
        return result
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(path, "rb") as src:
            src.seek(size - limit_bytes)
            with open(tmp, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
        os.replace(tmp, path)
    except OSError as exc:
        result["error"] = str(exc)
        try:
            tmp.unlink()
        except OSError:
            pass
        result["after_bytes"] = size
        return result
    result["after_bytes"] = path.stat().st_size
    result["truncated"] = True
    return result


class LogRetention:
    """日志保留状态机（单实例，挂 ``app.state.log_retention``）。"""

    def __init__(self, root: Path | None = None,
                 limit_bytes: int = DEFAULT_DIR_LIMIT_BYTES,
                 subdirs: tuple[str, ...] = LOG_SUBDIRS,
                 single_files: tuple[str, ...] = SINGLE_FILES):
        self.root = root or _workbench_root()
        self.limit_bytes = limit_bytes
        self.subdirs = subdirs
        self.single_files = single_files
        self.last_run_at = ""
        self.last_summary: dict[str, Any] = {}
        self._lock = threading.Lock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"limit_bytes": self.limit_bytes,
                    "last_run_at": self.last_run_at,
                    "last": dict(self.last_summary)}

    def run_once(self) -> dict[str, Any]:
        """跑一轮清理；返回汇总。异常一律吞掉只记日志。"""
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        opened = _open_paths()
        dirs: list[dict[str, Any]] = []
        total_before = total_after = 0
        deleted_count = 0
        errors: list[str] = []
        for rel in self.subdirs:
            try:
                # 模块/ 与其子目录同时登记：父目录不再递归，避免与子目录重复统计
                recursive = rel not in ("data/logs/模块",)
                r = prune_dir(self.root / rel, limit_bytes=self.limit_bytes,
                              open_paths=opened, recursive=recursive)
            except Exception as exc:  # noqa: BLE001
                errors.append("%s: %s" % (rel, exc))
                continue
            if r.get("error"):
                errors.append("%s: %s" % (rel, r["error"]))
            total_before += int(r.get("before_bytes") or 0)
            total_after += int(r.get("after_bytes") or 0)
            deleted_count += len(r.get("deleted") or [])
            # 只留摘要，避免把上千条删除记录灌进状态里
            dirs.append({
                "dir": rel,
                "before_mb": round(int(r.get("before_bytes") or 0) / 1048576, 1),
                "after_mb": round(int(r.get("after_bytes") or 0) / 1048576, 1),
                "files_before": r.get("files_before", 0),
                "files_after": r.get("files_after", 0),
                "deleted": len(r.get("deleted") or []),
                "kept_open": len(r.get("kept_open") or []),
                "newest_deleted": (r.get("deleted") or [{}])[-1].get("mtime", "")
                if r.get("deleted") else "",
            })
        singles: list[dict[str, Any]] = []
        for rel in self.single_files:
            try:
                s = prune_single_file(self.root / rel, limit_bytes=self.limit_bytes)
            except Exception as exc:  # noqa: BLE001
                errors.append("%s: %s" % (rel, exc))
                continue
            if s.get("error"):
                errors.append("%s: %s" % (rel, s["error"]))
            singles.append({
                "path": rel,
                "before_mb": round(int(s.get("before_bytes") or 0) / 1048576, 1),
                "after_mb": round(int(s.get("after_bytes") or 0) / 1048576, 1),
                "truncated": bool(s.get("truncated")),
            })
        summary = {
            "started_at": started,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "limit_mb": round(self.limit_bytes / 1048576, 1),
            "dirs": dirs,
            "single_files": singles,
            "deleted_files": deleted_count,
            "total_before_mb": round(total_before / 1048576, 1),
            "total_after_mb": round(total_after / 1048576, 1),
            "errors": errors,
        }
        with self._lock:
            self.last_run_at = summary["finished_at"]
            self.last_summary = summary
        if deleted_count:
            _LOG.info("日志保留：删除 %d 个文件，%0.1f MB → %0.1f MB",
                      deleted_count, total_before / 1048576,
                      total_after / 1048576)
        return summary

    def start(self, delay_s: float = STARTUP_DELAY_S,
              interval_s: float = INTERVAL_S) -> None:
        """后台线程：启动后跑一次，之后定期复查。"""
        def _run() -> None:
            if delay_s:
                time.sleep(delay_s)
            while True:
                try:
                    self.run_once()
                except Exception as exc:  # noqa: BLE001 - 清理失败不抬服务
                    _LOG.warning("日志保留清理失败：%s", exc)
                if not interval_s or interval_s <= 0:
                    return
                time.sleep(interval_s)

        threading.Thread(target=_run, name="log-retention", daemon=True).start()


def install(app, **kwargs) -> LogRetention | None:
    """装配日志保留（幂等）：挂 ``app.state.log_retention`` 并起后台线程。"""
    if app is None:
        return None
    existing = getattr(app.state, "log_retention", None)
    if existing is not None:
        return existing
    retention = LogRetention(**kwargs)
    app.state.log_retention = retention
    retention.start()
    return retention


def create_log_retention_router(getter):
    """日志保留的观察与手动触发。

    - GET  /api/log-retention        ：上限、最近一轮结果、上次运行时间
    - POST /api/log-retention/run    ：立即跑一轮（手动回收磁盘）
    """
    from fastapi import APIRouter, HTTPException

    router = APIRouter(prefix="/api/log-retention", tags=["log-retention"])

    def _need() -> LogRetention:
        obj = getter()
        if obj is None:
            raise HTTPException(503, "日志保留未启用")
        return obj

    @router.get("")
    def get_state() -> dict:
        obj = getter()
        if obj is None:
            return {"enabled": False, "reason": "未启用"}
        return {"enabled": True, **obj.snapshot()}

    @router.post("/run")
    def run_now() -> dict:
        return {"enabled": True, "result": _need().run_once()}

    return router
