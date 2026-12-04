"""日志保留策略测试（2026-12-04）。

守的是三条硬约束，任何一条破了都会造成不可逆后果：

1. **只删最老的**：超出上限必须从 mtime 最旧开始删，不能删到最近的会话。
2. **正在写的文件永不删**：进程还开着句柄时删掉，磁盘不释放、日志也断了。
3. **没超限就一个字节都不动**：清理不该是「每次跑都动一动」。

另测单文件日志裁尾（保留最近的部分）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from workbench.log_retention import (
    MIN_KEEP_FILES,
    LogRetention,
    prune_dir,
    prune_single_file,
)

MB = 1024 * 1024


def _write(path: Path, size_mb: float, age_min: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * int(size_mb * MB))
    t = time.time() - age_min * 60
    os.utime(path, (t, t))
    return path


def test_prune_dir_deletes_oldest_first(tmp_path):
    d = tmp_path / "logs"
    for i in range(6):
        _write(d / f"old-{i}.jsonl", 100, age_min=100 - i)  # 600MB，越老 index 越小
    keep = _write(d / "newest.jsonl", 100, age_min=0)

    r = prune_dir(d, limit_bytes=500 * MB, open_paths=set())

    assert r["before_bytes"] == 700 * MB
    assert r["after_bytes"] <= 500 * MB
    assert keep.exists(), "最新文件不能删"
    assert not (d / "old-0.jsonl").exists(), "最老的文件必须先删"
    assert not (d / "old-1.jsonl").exists()
    # 删掉的都在保留的之前（mtime 更旧）
    deleted_names = {Path(x["path"]).name for x in r["deleted"]}
    assert "old-0.jsonl" in deleted_names and "old-1.jsonl" in deleted_names


def test_open_files_are_never_deleted(tmp_path):
    d = tmp_path / "logs"
    _write(d / "a.jsonl", 300, age_min=50)
    live = _write(d / "live.jsonl", 300, age_min=40)  # 比 a 新，但仍超限
    _write(d / "c.jsonl", 100, age_min=1)

    r = prune_dir(d, limit_bytes=400 * MB, open_paths={str(live)})

    assert live.exists(), "正在写的文件绝不能删"
    assert str(live) in r["kept_open"]
    # 超限部分从可删的最老开始回收
    assert r["after_bytes"] <= 400 * MB


def test_dir_under_limit_is_untouched(tmp_path):
    d = tmp_path / "logs"
    files = [_write(d / f"f{i}.jsonl", 10, age_min=10 - i) for i in range(5)]

    before = {p: p.stat().st_mtime for p in files}
    r = prune_dir(d, limit_bytes=500 * MB, open_paths=set())

    assert r["deleted"] == []
    assert all(p.exists() for p in files)
    assert {p: p.stat().st_mtime for p in files} == before


def test_min_keep_prevents_wiping_directory(tmp_path):
    """上限优先，但目录不能被清空到 0 个文件（否则没法排查）。"""
    d = tmp_path / "logs"
    for i in range(5):
        _write(d / f"f{i}.jsonl", 100, age_min=10 - i)

    r = prune_dir(d, limit_bytes=1, open_paths=set())

    remaining = list(d.iterdir())
    assert len(remaining) >= MIN_KEEP_FILES
    assert r["files_after"] >= MIN_KEEP_FILES
    # 上限优先：即使只留一个，也必须是最近的那个
    assert remaining[0].name == "f4.jsonl"


def test_missing_dir_is_reported_not_raised(tmp_path):
    r = prune_dir(tmp_path / "nope", open_paths=set())
    assert r["error"] == "目录不存在"
    assert r["before_bytes"] == 0


def test_prune_single_file_keeps_tail(tmp_path):
    p = tmp_path / "bridge.log"
    p.write_bytes(b"A" * (2 * MB) + b"B" * (2 * MB))  # 前 2MB 旧、后 2MB 新

    r = prune_single_file(p, limit_bytes=2 * MB)

    assert r["truncated"] is True
    assert p.stat().st_size == 2 * MB
    assert p.read_bytes() == b"B" * (2 * MB), "保留的是尾部（最近的日志）"


def test_prune_single_file_skips_when_under_limit(tmp_path):
    p = tmp_path / "bridge.log"
    p.write_bytes(b"A" * MB)
    r = prune_single_file(p, limit_bytes=2 * MB)
    assert r["truncated"] is False
    assert p.stat().st_size == MB


def test_run_once_summarises_and_respects_limit(tmp_path):
    root = tmp_path
    (root / "data/logs/simcon").mkdir(parents=True)
    for i in range(7):
        _write(root / "data/logs/simcon" / f"s{i}.jsonl", 100, age_min=70 - i)

    rt = LogRetention(root=root, limit_bytes=500 * MB,
                      subdirs=("data/logs/simcon",), single_files=())
    summary = rt.run_once()

    assert summary["deleted_files"] >= 1
    assert summary["total_before_mb"] > summary["total_after_mb"]
    assert summary["total_after_mb"] <= 500
    assert rt.snapshot()["last_run_at"]
    # 摘要不把上千条删除明细灌进状态
    assert all("deleted" in d and isinstance(d["deleted"], int)
               for d in summary["dirs"])
