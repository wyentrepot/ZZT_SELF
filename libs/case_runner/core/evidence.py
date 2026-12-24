"""运行证据报告（REQS-0060）：判定结果自动带关键交互帧 + 自包含 HTML 报告。

用户口径：判定结果不能只有结论没有证据——每步的关键交互帧（时间 / 方向 /
帧 hex / 协议解析）要在**脚本内部**自动采好、自动渲染成 ``result.html``，
AI 与人只看结论，不花 token 去翻日志。

证据源：模拟集中器的帧日志（``<数据根>/logs/simcon/sc-*.jsonl``）。每行自带
``ts`` / ``ts_epoch`` / ``dir`` / ``frame_hex`` / ``afn`` / ``fn`` / ``parsed``
（解析树），采集层只按块执行窗口切片，不解析、不改判。

三个入口（全部**失败只降级，不影响结论**）：

- :func:`attach_frames`：落盘前把每步窗口内的帧回填进结果文档的 ``blocks[].frames``；
- :func:`write_html_report`：结果文档 → 同目录 ``result.html``（自包含，无外部依赖）；
- :func:`evidence_logs_dir`：按结果落盘根推出帧日志根（``<结果根>/../logs/simcon``）。
"""

from __future__ import annotations

import html
import json
import time
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import defaults

#: 单步采帧上限：正常一步几帧到几十帧，上限只为兜住「别的 Bot 在循环占口」的
#: 污染窗口（超限如实标 ``truncated``，不静默截断）。
FRAME_CAP_PER_BLOCK = 200

#: 窗口边界容差（秒）：日志时间戳与执行打点的钟差/取整误差。
FRAME_WINDOW_SLACK_S = 0.05

#: 报告文件名（与 result.json 同目录）。
REPORT_FILENAME = "result.html"


def evidence_logs_dir(result_dir: Path | str) -> Path:
    """按结果落盘根推帧日志根：``<数据根>/case_runs`` ↔ ``<数据根>/logs/simcon``。

    优先兄弟目录（CLI 默认布局）；工作台把 run 落在别的存储根时，帧日志仍写
    仓库 ``data/logs/simcon``（跟着工作台进程的工作目录走）——兄弟目录不存在
    就回仓库根兜底。两边都不存在时返回兄弟路径，采集层自行判空。
    """
    sibling = (Path(result_dir).parent / "logs" / "simcon").resolve()
    if sibling.is_dir():
        return sibling
    repo_logs = (defaults.REPO_ROOT / "data" / "logs" / "simcon").resolve()
    return repo_logs if repo_logs.is_dir() else sibling


def evidence_db_path(result_dir: Path | str) -> Path | None:
    """帧数据库（``frame_log`` 表，模拟集中器会话帧同步落库）的只读来源。

    主源：库查询毫秒级（表按天滚动清理，体量小）；文件日志降级兜底。
    路径解析与 :func:`evidence_logs_dir` 同口径：兄弟存储根优先，仓库 data 根兜底。
    """
    sibling = (Path(result_dir).parent / "listener_13762.sqlite").resolve()
    if sibling.is_file():
        return sibling
    repo_db = (defaults.REPO_ROOT / "data" / "listener_13762.sqlite").resolve()
    return repo_db if repo_db.is_file() else None


def _load_frames_db(db_path: Path | str, lo: float, hi: float) -> list[dict[str, Any]]:
    """从帧数据库读窗口内的帧（只读连接；库打不开 / 查询失败 = 空走降级）。"""
    try:
        import sqlite3

        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            rows = conn.execute(
                "SELECT ts, ts_epoch, dir, updown, afn, fn, frame_hex, parsed "
                "FROM frame_log WHERE ts_epoch >= ? AND ts_epoch <= ? ORDER BY ts_epoch",
                (lo, hi),
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 库不可用就走文件日志降级
        return []
    frames: list[dict[str, Any]] = []
    for ts, ts_epoch, direction, updown, afn, fn, frame_hex, parsed in rows:
        parsed_obj: Any = {}
        if parsed:
            try:
                parsed_obj = json.loads(parsed)
            except ValueError:
                parsed_obj = {}
        frames.append(
            {
                "ts": ts,
                "ts_epoch": ts_epoch,
                "dir": direction or "",
                "updown": updown or "",
                "afn": afn or "",
                "fn": fn or "",
                "frame_hex": frame_hex or "",
                "parsed": parsed_obj,
            }
        )
    return frames


def _load_frames(logs_dir: Path | str, *, since_mtime: float = 0.0) -> list[dict[str, Any]]:
    """读帧日志行（坏行忽略）；无目录 / 读不了 = 空（证据是附加物）。

    ``since_mtime``：只读「最后写入时刻晚于它」的文件——一个窗口之前的帧不可能
    出现在此后没再写过的文件里。帧日志文件数以万计（历史 6 千+），不预筛会拖垮落盘。
    """
    root = Path(logs_dir)
    if not root.is_dir():
        return []
    frames: list[dict[str, Any]] = []
    try:
        for path in sorted(root.glob("sc-*.jsonl")):
            try:
                if since_mtime > 0 and path.stat().st_mtime < since_mtime:
                    continue
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get("frame_hex"):
                        frames.append(item)
            except OSError:
                continue
    except OSError:
        return []
    frames.sort(key=lambda item: float(item.get("ts_epoch") or 0.0))
    return frames


def collect_frames(
    logs_dir: Path | str,
    started_at: float,
    finished_at: float,
    *,
    cap: int = FRAME_CAP_PER_BLOCK,
    preloaded: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """切一个执行窗口内的帧：``{frames: [...], truncated: bool, total: int}``。

    窗口无效（没执行）返回空；帧按时间升序，超上限保留最早的并如实标记。
    ``preloaded``：调用方已批量读好的帧列表（attach_frames 逐块复用，避免重读文件）。
    """
    empty: dict[str, Any] = {"frames": [], "truncated": False, "total": 0}
    if started_at <= 0 or finished_at < started_at:
        return empty
    lo = started_at - FRAME_WINDOW_SLACK_S
    hi = finished_at + FRAME_WINDOW_SLACK_S
    picked: list[dict[str, Any]] = []
    source = preloaded if preloaded is not None else _load_frames(
        logs_dir, since_mtime=lo
    )
    for item in source:
        try:
            ts_epoch = float(item.get("ts_epoch") or 0.0)
        except (TypeError, ValueError):
            continue
        if lo <= ts_epoch <= hi:
            picked.append(
                {
                    "ts": item.get("ts", ""),
                    "dir": item.get("dir", ""),
                    "updown": item.get("updown", ""),
                    "afn": item.get("afn", ""),
                    "fn": item.get("fn", ""),
                    "frame_hex": item.get("frame_hex", ""),
                    "parsed": item.get("parsed") or {},
                }
            )
    total = len(picked)
    return {
        "frames": picked[:cap],
        "truncated": total > cap,
        "total": total,
    }


def _iter_case_dicts(document: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """遍历结果文档里的每条用例字典（CLI 形 ``cases`` / 读模型形 ``results`` 都认）。

    引用式流程的零碎单列（每步的 ``sub_case``）也算一条用例——它自己的块
    同样有执行窗口，同样值得带帧。
    """
    cases = document.get("cases") or document.get("results") or []
    for case in cases:
        if not isinstance(case, dict):
            continue
        yield case
        for block in case.get("blocks") or []:
            if isinstance(block, dict) and isinstance(block.get("sub_case"), dict):
                yield block["sub_case"]


_AUTO_DB = object()  # 哨兵：db_path 未显式指定 → 按落盘根自动解析


def attach_frames(
    document: dict[str, Any],
    logs_dir: Path | str,
    *,
    cap: int = FRAME_CAP_PER_BLOCK,
    db_path: Path | str | object = _AUTO_DB,
) -> int:
    """把每步窗口内的帧回填进 ``blocks[].frames``，返回带帧的步数。

    **原地改**传入文档（落盘前调用）；没帧的步保持 ``frames: []`` 占位不变。
    证据源优先帧数据库（毫秒级），不可用时降级按修改时间预筛文件日志。
    ``db_path``：不传 = 自动解析；显式传 ``None`` = 强制走文件日志（测试降级口径）。
    """
    filled = 0
    blocks_all: list[tuple[dict[str, Any], float, float]] = []
    for case in _iter_case_dicts(document):
        for block in case.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            started = _to_epoch(block.get("started_at_epoch"))
            finished = _to_epoch(block.get("finished_at_epoch"))
            if started <= 0:
                continue
            blocks_all.append((block, started, max(finished, started)))
    if not blocks_all:
        return 0
    global_lo = min(start for _, start, _ in blocks_all) - FRAME_WINDOW_SLACK_S
    global_hi = max(finish for _, _, finish in blocks_all) + FRAME_WINDOW_SLACK_S
    preloaded: list[dict[str, Any]] | None = None
    if db_path is _AUTO_DB:
        db_path = evidence_db_path(logs_dir)
    if db_path:
        preloaded = _load_frames_db(db_path, global_lo, global_hi)
    if preloaded is None:
        preloaded = _load_frames(
            logs_dir, since_mtime=global_lo
        )
    for block, started, finished in blocks_all:
        picked = collect_frames(logs_dir, started, finished, cap=cap, preloaded=preloaded)
        block["frames"] = picked["frames"]
        block["frames_truncated"] = picked["truncated"]
        block["frames_total"] = picked["total"]
        if picked["frames"]:
            filled += 1
    return filled


def _to_epoch(value: Any) -> float:
    """块记录里的执行窗口字段（epoch 秒）转 float；无效 = 0。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------- #
# HTML 报告（自包含，无外部依赖，纯服务端拼接）
# --------------------------------------------------------------------------- #

_CSS = """
body{font:14px/1.5 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;margin:0;
background:#f6f7f9;color:#1c2330}
.wrap{max-width:1080px;margin:0 auto;padding:20px}
h1{font-size:18px;margin:0 0 4px}h2{font-size:15px;margin:20px 0 8px}
h3{font-size:13px;margin:14px 0 6px;color:#51606f}
.muted{color:#7a8694;font-size:12px}
.badge{display:inline-block;padding:2px 10px;border-radius:10px;font-size:12px;font-weight:600}
.pass{background:#e5f6ec;color:#177245}.fail{background:#fdeaea;color:#b3261e}
.blocked{background:#fff4e0;color:#9a6b00}.inconclusive{background:#eceff3;color:#51606f}
.card{background:#fff;border:1px solid #e3e7ec;border-radius:8px;padding:12px 14px;margin:10px 0}
table{border-collapse:collapse;width:100%;font-size:12px;margin:6px 0}
th,td{border:1px solid #e3e7ec;padding:4px 8px;text-align:left;vertical-align:top}
th{background:#f0f3f7;color:#51606f;font-weight:600}
code,.hex{font:12px/1.4 ui-monospace,Consolas,monospace;word-break:break-all}
.dir-tx{color:#177245;font-weight:600}.dir-rx{color:#b35c00;font-weight:600}
details{margin:4px 0}summary{cursor:pointer;color:#2c5fb3;font-size:12px}
.kv{margin:2px 0}.kv b{color:#51606f;font-weight:600}
tr.subrow td{color:#7a8694;font-size:11px;background:#fbfcfd}
.obs{background:#f8fafc;border-left:3px solid #c9d4e0;padding:6px 10px;margin:6px 0;font-size:12px}
"""


def _badge(verdict: str) -> str:
    v = str(verdict or "").lower()
    return '<span class="badge %s">%s</span>' % (html.escape(v or "inconclusive"), html.escape(v or "—"))


def _render_parsed(parsed: Mapping[str, Any]) -> str:
    """解析树 → 紧凑文本（字段名: 值 [hex]），一行一字段。"""
    fields = parsed.get("fields")
    rows: list[str] = []
    if isinstance(fields, Mapping):
        for name, spec in fields.items():
            if isinstance(spec, Mapping):
                rows.append(
                    "%s = %s%s" % (name, spec.get("value", ""), " [%s]" % spec["hex"] if spec.get("hex") else "")
                )
            else:
                rows.append("%s = %s" % (name, spec))
    structure = parsed.get("structure", "")
    head = ("结构：%s；" % structure) if structure else ""
    if not rows:
        return html.escape(head + str(parsed.get("raw_hex", ""))[:80])
    return html.escape(head) + "<br><code>" + "<br>".join(html.escape(r) for r in rows) + "</code>"


def _render_frames(frames: list[Mapping[str, Any]], *, truncated: bool, total: int) -> str:
    if not frames:
        return '<p class="muted">本步窗口内无帧（未执行 / 该步不发帧 / 窗口内无交互）。</p>'
    rows = []
    for f in frames:
        direction = str(f.get("dir") or "")
        dir_label = {"tx": "下发", "rx": "收到"}.get(direction, direction or "—")
        afn_fn = "%s-%s" % (f.get("afn") or "??", f.get("fn") or "??")
        parsed_html = _render_parsed(f.get("parsed") or {})
        rows.append(
            "<tr><td>%s</td><td class='dir-%s'>%s</td><td>%s</td>"
            "<td><details><summary>解析</summary><div>%s</div></details></td>"
            "<td><span class='hex'>%s</span></td></tr>"
            % (
                html.escape(str(f.get("ts") or "")),
                html.escape(direction),
                dir_label,
                html.escape(afn_fn),
                parsed_html,
                html.escape(str(f.get("frame_hex") or "")),
            )
        )
    note = ""
    if truncated:
        note = '<p class="muted">⚠ 超 %d 帧上限，仅保留最早 %d 帧（共 %d，疑有别的占用者刷帧）。</p>' % (
            FRAME_CAP_PER_BLOCK, FRAME_CAP_PER_BLOCK, total
        )
    return (
        note
        + "<table><tr><th>时间</th><th>方向</th><th>AFN-FN</th><th>协议解析</th><th>帧 hex</th></tr>"
        + "".join(rows)
        + "</table>"
    )


def _render_block(block: Mapping[str, Any]) -> str:
    label = str(block.get("step_id") or block.get("block_id") or "")
    state = str(block.get("state") or "")
    message = str(block.get("message") or block.get("detail") or "")
    duration = block.get("duration_s") or 0
    started = str(block.get("started_at") or "")
    frames = block.get("frames") or []
    head = (
        "<h3>%s　%s　<span class='muted'>%s · %.1fs</span></h3>"
        % (html.escape(label), _badge(_state_to_outcome(state)), html.escape(started), float(duration or 0))
    )
    obs = block.get("observation") or {}
    obs_html = ""
    if isinstance(obs, Mapping) and obs.get("values"):
        pairs = "".join(
            "<div class='kv'><b>%s</b>：%s</div>" % (html.escape(str(k)), html.escape(str(v)))
            for k, v in obs["values"].items()
        )
        obs_html = "<div class='obs'>%s</div>" % pairs
    frames_html = _render_frames(frames, truncated=bool(block.get("frames_truncated")), total=int(block.get("frames_total") or 0))
    params = block.get("params") or {}
    params_html = ""
    if params:
        params_html = (
            "<details><summary>下发参数</summary><div class='obs'>%s</div></details>"
            % "".join(
                "<div class='kv'><b>%s</b>：%s</div>" % (html.escape(str(k)), html.escape(str(v)))
                for k, v in params.items()
            )
        )
    return head + obs_html + "<p>" + html.escape(message) + "</p>" + params_html + frames_html


def _state_to_outcome(state: str) -> str:
    return {"pass": "pass", "fail": "fail", "blocked": "blocked", "skipped": "blocked"}.get(state, "inconclusive")


def render_html(document: Mapping[str, Any]) -> str:
    """结果文档 → 自包含 HTML（结论徽标 + 每步判据 + 交互帧时间线 + 解析）。"""
    run_id = str(document.get("run_id") or "")
    verdict = str(document.get("verdict") or "")
    started = str(document.get("started_at") or "")
    finished = str(document.get("finished_at") or "")
    duration = document.get("duration_s") or 0
    bench_facts = ((document.get("bench") or {}).get("facts")) or {}
    bench_html = "".join(
        "<div class='kv'><b>%s</b>：%s</div>" % (html.escape(k), html.escape(str((v or {}).get("detail") or (v or {}).get("state") or "")))
        for k, v in bench_facts.items()
    ) or "<div class='kv muted'>未启用预检</div>"
    case_sections: list[str] = []
    summary_rows: list[str] = []
    cases = [c for c in (document.get("cases") or document.get("results") or []) if isinstance(c, dict)]
    for case in cases:
        verdict_c = str(case.get("verdict") or "")
        title = str(case.get("title") or case.get("case_id") or "")
        dur_c = case.get("duration_s") or case.get("duration_seconds") or 0
        # 总表：测试项 / 流程名 → 结果（用户口径：先看结论一览，再下钻证据）
        summary_rows.append(
            "<tr><td>%s</td><td>%s</td><td>%.1fs</td></tr>"
            % (html.escape(title), _badge(verdict_c), float(dur_c or 0))
        )
        # 被引用零碎单独成行（缩进挂在本流程名下，结论一目了然）
        for block in case.get("blocks") or []:
            sub = block.get("sub_case") if isinstance(block, dict) else None
            if not isinstance(sub, dict):
                continue
            sub_title = str(sub.get("title") or sub.get("case_id") or "")
            summary_rows.append(
                "<tr class='subrow'><td>└ %s</td><td>%s</td><td>—</td></tr>"
                % (html.escape("零碎 " + sub_title), _badge(str(sub.get("verdict") or "")))
            )
        blocks_html = "".join(_render_block(b) for b in (case.get("blocks") or []) if isinstance(b, dict))
        case_sections.append(
            "<div class='card'><h2>%s　%s</h2>%s</div>"
            % (html.escape(title), _badge(verdict_c), blocks_html or "<p class='muted'>无步骤记录</p>")
        )
    if not case_sections:
        case_sections.append("<p class='muted'>文档里没有用例明细。</p>")
    summary_html = (
        "<div class='card'><h2>测试项一览</h2>"
        "<table><tr><th>测试项 / 流程</th><th>结果</th><th>耗时</th></tr>"
        + "".join(summary_rows) + "</table></div>"
        if summary_rows else ""
    )
    return (
        "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
        "<title>运行证据报告 %s</title><style>%s</style></head><body><div class='wrap'>"
        "<h1>运行证据报告　%s　%s</h1>"
        "<p class='muted'>run_id：%s　起 %s　止 %s　耗时 %.1fs</p>"
        "%s"
        "<div class='card'><h2>台架快照</h2>%s</div>"
        "%s"
        "<p class='muted'>REQS-0060 · 本报告由脚本在落盘时自动生成，帧取自模拟集中器帧日志，判定与解析零人工参与。</p>"
        "</div></body></html>"
    ) % (
        html.escape(run_id),
        _CSS,
        html.escape(run_id),
        _badge(verdict),
        html.escape(run_id),
        html.escape(started),
        html.escape(finished),
        float(duration or 0),
        summary_html,
        bench_html,
        "".join(case_sections),
    )


def write_html_report(document: Mapping[str, Any], run_dir: Path | str) -> Path | None:
    """写 ``<run_dir>/result.html``；失败返回 None（不影响结论）。"""
    try:
        path = Path(run_dir) / REPORT_FILENAME
        path.write_text(render_html(document), encoding="utf-8")
        return path
    except Exception:  # noqa: BLE001 - 报告是附加物
        return None


def now_epoch() -> float:
    """给报告头部用的当前时刻（与执行打点同源：``time.time()``）。"""
    return time.time()
