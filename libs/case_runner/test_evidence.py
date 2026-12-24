"""REQS-0060 运行证据报告测试：窗口切帧 / 帧库主源 / 自包含 HTML。

口径（用户拍板）：判定结果必须自带证据链——每步的关键交互帧（时间 / 方向 /
帧 hex / 协议解析）由脚本在落盘时自动采集并渲染成 result.html，AI 与人只看
结论不翻日志。本文件冻结三层行为：

1. :mod:`case_runner.core.evidence` 采集层：按块执行窗口切帧，帧库优先、
   文件日志降级，超上限如实标记不静默截断；
2. HTML 报告：自包含（无外部依赖）、结论徽标 + 判据 + 帧时间线 + 解析树，
   全量转义（声明文本里的尖括号不得变成标签）；
3. 块记录的执行窗口字段：没执行的步窗口为空，证据层对它不采帧。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from case_runner.core.evidence import (
    FRAME_CAP_PER_BLOCK,
    attach_frames,
    collect_frames,
    evidence_logs_dir,
    render_html,
    write_html_report,
)

_NOW = time.time()


def _mk_db(tmp_path: Path, frames: list[dict]) -> Path:
    """造一个临时帧库（frame_log 表结构与正式库一致，主源口径）。"""
    db = tmp_path / "listener_13762.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE frame_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT NOT NULL, seq INTEGER NOT NULL, ts TEXT NOT NULL, "
        "ts_epoch REAL NOT NULL, dir TEXT NOT NULL, kind TEXT, run_id TEXT, "
        "afn TEXT, fn TEXT, updown TEXT, frame_hex TEXT NOT NULL, parsed TEXT)"
    )
    for f in frames:
        conn.execute(
            "INSERT INTO frame_log(session_id, seq, ts, ts_epoch, dir, afn, fn, "
            "updown, frame_hex, parsed) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "sc-test", f.get("seq", 0), f["ts"], f["ts_epoch"], f.get("dir", "tx"),
                f.get("afn"), f.get("fn"), f.get("updown", "down"),
                f["frame_hex"],
                json.dumps(f.get("parsed"), ensure_ascii=False) if f.get("parsed") else None,
            ),
        )
    conn.commit()
    conn.close()
    return db


def _frame(epoch: float, *, direction: str = "tx", hex_: str = "6810...16", parsed=None) -> dict:
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch)),
        "ts_epoch": epoch,
        "dir": direction,
        "afn": "10",
        "fn": "F4",
        "updown": "up",
        "frame_hex": hex_,
        "parsed": parsed or {"structure": "1376.2", "fields": {"长度L": {"name": "长度L", "value": 16, "hex": "0010"}}},
    }


# --------------------------------------------------------------------------- #
# 1. 采集层
# --------------------------------------------------------------------------- #


def test_collect_frames_picks_window_from_db(tmp_path):
    from case_runner.core.evidence import _load_frames_db

    db = _mk_db(tmp_path, [
        _frame(_NOW - 30),
        _frame(_NOW - 10),
        _frame(_NOW + 30),
    ])
    preloaded = _load_frames_db(db, _NOW - 60, _NOW + 60)
    assert len(preloaded) == 3
    picked = collect_frames(tmp_path, _NOW - 12, _NOW - 8, preloaded=preloaded)
    assert picked["total"] == 1 and not picked["truncated"]
    assert picked["frames"][0]["frame_hex"].startswith("6810")
    assert picked["frames"][0]["parsed"]["fields"]["长度L"]["value"] == 16


def test_collect_frames_empty_window_and_no_execute():
    picked = collect_frames("/tmp", 0, 0)
    assert picked == {"frames": [], "truncated": False, "total": 0}


def test_attach_frames_prefers_db_and_fills_blocks(tmp_path):
    from case_runner.core.evidence import _load_frames_db

    db = _mk_db(tmp_path, [_frame(_NOW - 5), _frame(_NOW - 4, direction="rx")])
    document = {
        "cases": [
            {
                "case_id": "c1",
                "blocks": [
                    {"block_id": "b1", "started_at_epoch": _NOW - 6, "finished_at_epoch": _NOW - 3, "frames": []},
                    {"block_id": "skipped", "started_at_epoch": 0, "frames": []},
                ],
            }
        ]
    }
    logs_dir = tmp_path / "logs" / "simcon"   # 不存在：库不可用时走文件降级 = 空
    filled = attach_frames(document, logs_dir, db_path=db)
    assert filled == 1
    blocks = document["cases"][0]["blocks"]
    assert len(blocks[0]["frames"]) == 2
    assert blocks[0]["frames"][1]["dir"] == "rx"
    assert blocks[1]["frames"] == []          # 没执行的步不采帧


def test_attach_frames_falls_back_to_jsonl_files(tmp_path):
    logs_dir = tmp_path / "logs" / "simcon"
    logs_dir.mkdir(parents=True)
    lines = [
        json.dumps({"ts": "t0", "ts_epoch": _NOW - 100, "dir": "tx", "frame_hex": "old"}),
        json.dumps({"ts": "t1", "ts_epoch": _NOW - 5, "dir": "rx", "frame_hex": "6810aa16", "afn": "10", "fn": "F4"}),
    ]
    (logs_dir / "sc-20261224-000000-x.jsonl").write_text("\n".join(lines), encoding="utf-8")
    document = {"cases": [{"blocks": [{"block_id": "b", "started_at_epoch": _NOW - 6, "finished_at_epoch": _NOW - 2, "frames": []}]}]}
    filled = attach_frames(document, logs_dir, db_path=None)  # 无库 → 文件日志
    assert filled == 1
    assert document["cases"][0]["blocks"][0]["frames"][0]["frame_hex"] == "6810aa16"


def test_attach_frames_marks_truncation(tmp_path):
    db_frames = [_frame(_NOW - 12 + i * 0.01) for i in range(FRAME_CAP_PER_BLOCK + 10)]
    db = _mk_db(tmp_path, db_frames)
    document = {"cases": [{"blocks": [{"block_id": "b", "started_at_epoch": _NOW - 13, "finished_at_epoch": _NOW - 1, "frames": []}]}]}
    attach_frames(document, tmp_path, db_path=db)
    block = document["cases"][0]["blocks"][0]
    assert len(block["frames"]) == FRAME_CAP_PER_BLOCK
    assert block["frames_truncated"] is True and block["frames_total"] == FRAME_CAP_PER_BLOCK + 10


def test_attach_frames_covers_sub_case_blocks(tmp_path):
    """零碎单列（sub_case）里的块同样有窗口，同样采帧（REQS-0059 × 0060 交叉）。"""
    db = _mk_db(tmp_path, [_frame(_NOW - 5)])
    document = {"cases": [{"blocks": [{"block_id": "proc", "started_at_epoch": _NOW - 6, "finished_at_epoch": _NOW - 3, "frames": [],
                                        "sub_case": {"case_id": "nwk_onnet", "blocks": [{"block_id": "b2", "started_at_epoch": _NOW - 6, "finished_at_epoch": _NOW - 3, "frames": []}]}}]}]}
    attach_frames(document, tmp_path, db_path=db)
    assert document["cases"][0]["blocks"][0]["sub_case"]["blocks"][0]["frames"]


# --------------------------------------------------------------------------- #
# 2. HTML 报告
# --------------------------------------------------------------------------- #


def _doc() -> dict:
    started = _NOW - 10
    return {
        "run_id": "20261224-120000-test",
        "verdict": "pass",
        "started_at": "2026-12-24T12:00:00",
        "finished_at": "2026-12-24T12:00:10",
        "duration_s": 10.0,
        "bench": {"facts": {"bench.simcon_online": {"state": "yes", "detail": "simcon 在线"}}},
        "cases": [
            {
                "case_id": "meter_daily",
                "title": "抄表日常流程测试",
                "verdict": "pass",
                "blocks": [
                    {
                        "block_id": "archive_ready", "step_id": "archive_ready",
                        "state": "pass", "outcome": "pass",
                        "detail": "档案同步流程测试：通过", "message": "档案同步流程测试：通过",
                        "started_at": "2026-12-24T12:00:01", "duration_s": 2.5,
                        "observation": {"values": {"请求表地址": "123456789012"}},
                        "params": {"meter_addr": "123456789012"},
                        "frames": [_frame(_NOW - 8)],
                        "frames_truncated": False, "frames_total": 1,
                    },
                ],
            }
        ],
    }


def test_html_report_is_self_contained_and_escaped(tmp_path):
    out = write_html_report(_doc(), tmp_path)
    assert out is not None and out.is_file()
    html = out.read_text(encoding="utf-8")
    assert html.startswith("<!doctype html>")
    assert "测试项一览" in html and "抄表日常流程测试" in html
    assert "抄表日常流程测试" in html and "badge pass" in html
    assert "6810" in html and "长度L" in html          # 帧 hex + 解析字段都在
    assert "123456789012" in html                      # 参数 / 观测都在
    assert "href=" not in html and "src=" not in html  # 自包含：无外链资源
    # 转义：观测值里塞标签不得变成真标签
    doc = _doc()
    doc["cases"][0]["blocks"][0]["observation"]["values"] = {"备注": "<script>alert(1)</script>"}
    html2 = render_html(doc)
    assert "<script>" not in html2 and "&lt;script&gt;" in html2


def test_html_report_renders_fail_and_empty_frames():
    doc = _doc()
    doc["verdict"] = "fail"
    doc["cases"][0]["verdict"] = "fail"
    doc["cases"][0]["blocks"][0]["state"] = "fail"
    doc["cases"][0]["blocks"][0]["frames"] = []
    html = render_html(doc)
    assert "badge fail" in html
    assert "本步窗口内无帧" in html


def test_html_report_renders_results_shaped_document():
    """读模型形（results）的文档同样可渲染（工作台 _persist 口径）。"""
    doc = _doc()
    doc["results"] = doc.pop("cases")
    doc["results"][0]["title"] = "抄表日常流程测试"
    html = render_html(doc)
    assert "抄表日常流程测试" in html and "6810" in html


def test_evidence_logs_dir_sibling_then_repo(tmp_path):
    runs = tmp_path / "storage" / "case_runs"
    logs = tmp_path / "storage" / "logs" / "simcon"
    logs.mkdir(parents=True)
    assert evidence_logs_dir(runs) == logs.resolve()      # 兄弟目录优先
    empty_runs = tmp_path / "other" / "case_runs"
    from case_runner.core import defaults

    assert evidence_logs_dir(empty_runs) == (defaults.REPO_ROOT / "data" / "logs" / "simcon").resolve()
