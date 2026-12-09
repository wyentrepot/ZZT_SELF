"""解析后端运行期重探测 + 索引补解析（侦听台 parse_backend 缺陷回归）。

现场问题（2026-12-09）：工作台先起、Windows 解析网关后起，`_build_parser_service`
只在启动时探一次，失败就永久停在 none 档，索引里 2.7 万帧 frm_type 全空；
CLI 也看不出是档位问题还是帧没这个字段，只能去翻 sqlite。

本组测试钉死四件事：
1. 档位按 TTL 重探测：none → remote 不需要重建对象（等价于不重启进程）；
2. 解析调用失败立刻置脏，下一次调用重新判定（网关中途掉线/恢复）；
3. none 档状态自带原因码与恢复方法，接口/CLI 可以直接原样展示；
4. 索引能就地补解析（只补空、不覆盖），历史索引明确拒绝并给重建提示。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "libs"))

import pytest

from listener.index_registry import ListenerIndexRegistry
from listener.log_service import LogFileService
from listener.parser_backend import ParseBackendUnavailable, ParserBackend

MISSING_DEEP = ("summary_json IS NULL OR TRIM(COALESCE(summary_json, '')) "
                "IN ('', 'null', '{}')")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Service:
    """可切换行为的假解析后端（模拟网关在线/掉线）。"""

    parse_backend = "remote"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = 0

    def parse_summary(self, value):
        self.calls += 1
        if self.fail:
            raise RuntimeError("网关断开了")
        return {"simple": {"FrmType": "中央信标", "SNID": "000000000001"}}

    def parse(self, value):
        return {"simple": {}, "full": {}}

    def version(self):
        if self.fail:
            raise RuntimeError("网关断开了")
        return {"name": "GW_SMAnalysis", "version": "V1.0.23"}


class _Probe:
    """可切换的探测桩：记录调用次数，返回预设结果。"""

    def __init__(self, ok: bool = False, reason: str = "unreachable"):
        self.ok = ok
        self.reason = reason
        self.calls = 0

    def __call__(self, url=None, timeout=2.0):
        self.calls += 1
        if self.ok:
            return {"ok": True, "backend": "remote", "url": url or "", "reason": "",
                    "detail": "网关在线", "version": {"version": "V1.0.23"}}
        return {"ok": False, "backend": "remote", "url": url or "",
                "reason": self.reason, "detail": "ConnectError: refused"}


def _no_local():
    raise ImportError("本机没有 net8.0 解析库")


def _backend(probe, clock, services):
    """services: 每建一个远程客户端就弹出一个 _Service（便于观察重建）。"""
    def remote_factory(url):
        return services.pop(0) if services else _Service()

    return ParserBackend(ttl=30.0, clock=clock, local_factory=_no_local,
                         remote_factory=remote_factory, url_resolver=lambda: "http://gw:8700",
                         probe=probe)


# --------------------------------------------------------------------------- #
# 1. TTL 重探测：none → remote，不需要重建对象（=不重启进程）
# --------------------------------------------------------------------------- #
def test_backend_recovers_from_none_when_gateway_comes_up():
    clock = _Clock()
    probe = _Probe(ok=False)
    service = _Service()
    backend = _backend(probe, clock, [service])

    state = backend.state()
    assert state["parse_backend"] == "none"
    assert state["reason"] == "unreachable"
    assert state["how_to_fix"]

    # 网关起来了：TTL 到期后自动接上，不重建 backend
    probe.ok = True
    clock.advance(31)
    state = backend.state()
    assert state["parse_backend"] == "remote"
    assert backend.parse_summary("7E")["simple"]["FrmType"] == "中央信标"
    assert probe.calls >= 2


def test_backend_ttl_caches_probe_between_calls():
    clock = _Clock()
    probe = _Probe(ok=True)
    backend = _backend(probe, clock, [_Service()])

    backend.state()
    first = probe.calls
    clock.advance(5)          # 未到 TTL
    backend.state()
    assert probe.calls == first  # 不重复探测


# --------------------------------------------------------------------------- #
# 2. 解析失败置脏 → 下一次立刻重探测（网关中途掉线再恢复）
# --------------------------------------------------------------------------- #
def test_backend_reprobes_after_parse_failure():
    clock = _Clock()
    probe = _Probe(ok=True)
    broken = _Service(fail=True)
    healthy = _Service()
    backend = _backend(probe, clock, [broken, healthy])

    assert backend.state()["parse_backend"] == "remote"
    with pytest.raises(RuntimeError):
        backend.parse_summary("7E")
    # 解析失败置脏后，下一次判定立刻重探（不等 TTL）：网关真掉线就落 none
    probe.ok = False
    assert backend.state()["parse_backend"] == "none"
    assert backend.state()["reason"] == "unreachable"
    # 网关恢复：none 档按更短的复查周期自动接上（不用重启、也不用等满 TTL）
    probe.ok = True
    clock.advance(11)
    assert backend.state()["parse_backend"] == "remote"
    assert backend.parse_summary("7E")["simple"]["FrmType"] == "中央信标"


def test_none_backend_raises_with_state():
    clock = _Clock()
    backend = _backend(_Probe(ok=False), clock, [])
    with pytest.raises(ParseBackendUnavailable) as excinfo:
        backend.parse_summary("7E")
    assert excinfo.value.state["parse_backend"] == "none"
    assert excinfo.value.state["reason"] == "unreachable"


def test_not_configured_reason_is_reported():
    backend = ParserBackend(url_resolver=lambda: None, local_factory=_no_local)
    state = backend.state()
    assert state["parse_backend"] == "none"
    assert state["reason"] == "not_configured"


# --------------------------------------------------------------------------- #
# 3/4. 索引补解析：只补空、不覆盖；历史索引拒绝并给方向
# --------------------------------------------------------------------------- #
RAW = "7E 81 09 0B 00 00 00 00 00 00 00 00 00 00 7E"


def _service_with_blank_index(tmp_path):
    registry = ListenerIndexRegistry(tmp_path / "indexes")
    service = LogFileService(parser=None, database_path=tmp_path / "default.sqlite3",
                             index_registry=registry)
    service.append_frames([("1", "00:00:01.000", RAW), ("2", "00:00:02.000", RAW)])
    return registry, service


def test_reparse_fills_blank_deep_columns(tmp_path):
    registry, service = _service_with_blank_index(tmp_path)
    current = registry.current_index_id()
    stats = service._deep_stats(current)
    assert stats == {"frames": 2, "deep_frames": 0, "missing": 2, "parse_errors": 0}

    service.parser = _Service()
    result = service.reparse_current()
    assert result["updated"] == 2 and result["failed"] == 0
    assert result["index_id"] == current

    stats = service._deep_stats(current)
    assert stats["missing"] == 0 and stats["deep_frames"] == 2


def test_reparse_is_idempotent_and_does_not_overwrite(tmp_path):
    registry, service = _service_with_blank_index(tmp_path)
    service.parser = _Service()
    service.reparse_current()
    calls_before = service.parser.calls
    again = service.reparse_current()
    assert again["scanned"] == 0 and again["updated"] == 0
    assert service.parser.calls == calls_before  # 已有结果不再重解析


def test_reparse_refuses_history_index(tmp_path):
    registry, service = _service_with_blank_index(tmp_path)
    service.parser = _Service()
    other = "idx-19700101-000000-deadbeef"
    with pytest.raises(RuntimeError) as excinfo:
        service.reparse_current(index_id=other)
    assert "重新建索引" in str(excinfo.value)


def test_frames_page_reports_backend_and_hint(tmp_path):
    registry, service = _service_with_blank_index(tmp_path)
    current = registry.current_index_id()
    page = service.list_index_frames(current, limit=10)
    assert page["parse"]["parse_backend"] == "none"
    assert page["deep_parse"]["missing"] == 2
    assert "网关" in page["reparse_hint"]

    service.parser = _Service()
    page = service.list_index_frames(current, limit=10)
    assert page["parse"]["parse_backend"] == "remote"
    assert "wb listener reparse" in page["reparse_hint"]
