"""模拟电表串口配置：读当前值、改 COM/串口参数，双文件同步落盘。

为什么需要它（2026-12-02）：
    模拟电表用哪个 Windows COM、什么波特率/校验位，原来只能手改两个文件——
    ``config/serial_bridge.json``（桥按它开 COM）与 ``config/serial_ports.json``
    （工作台按 mapping_id 打开时取参数）。现场换一根线、换一个口就没有任何
    入口，只能去翻文件；而且两处不同步会直接让``workbench_ready``判 false，
    台架就绪判定跟着变红。

本模块只做两个口的配置读写，不碰协议、不开串口：
- ``GET  /api/simeter-port``：当前配置（含默认值与可选项来源）。
- ``PUT  /api/simeter-port``：改配置，桥配置与工作台映射一起落盘（各自先备份）。

两条落盘约束：
1. **只改已知字段**，保留原文件其余内容与 key 顺序（桥配置里有别人加的口）。
2. **写桥配置先备份**（``.bak-simeter``），解析失败绝不写，避免把别人的配置写坏。
   桥每秒重载配置，写完 1 秒内自生效，不需要重启桥。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

#: 模拟电表在桥配置与工作台映射里的固定口 id。
SIMETER_PORT_ID = "simeter"

#: 可用校验位（PTY 侧恒为 N，真实校验由 Windows 桥侧实现；这里落的是物理参数）。
VALID_PARITIES = ("N", "E", "O")

#: 首屏默认值：换上新线、配置还没读到时用它，台架不至于因为"没填"而开不了工。
#: 9600/E/8/1 按用户 2026-12-02 指定（与现场模拟电表口一致）；仅作缺省回填，
#: 读到真实配置后一律以配置为准。
DEFAULTS: dict[str, Any] = {
    "windows_com": "",
    "baudrate": 9600,
    "bytesize": 8,
    "parity": "E",
    "stopbits": 1,
    "enabled": True,
}

#: 波特率常用档位（页面下拉用；也允许填任意 50..12000000 的整数）。
COMMON_BAUDRATES = (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)

_COM_PATTERN = re.compile(r"^COM\d+$", re.IGNORECASE)


class SimeterPortPayload(BaseModel):
    """PUT 请求体：只带要改的字段（未带即保持原值）。"""

    windows_com: str | None = None
    baudrate: int | None = None
    bytesize: int | None = None
    parity: str | None = None
    stopbits: int | None = None
    enabled: bool | None = None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_bridge_config_path() -> Path:
    env = os.environ.get("WORKBENCH_BRIDGE_CONFIG", "").strip()
    if env:
        return Path(env)
    return _repo_root() / "config" / "serial_bridge.json"


def _default_mapping_config_path() -> Path:
    env = os.environ.get("WORKBENCH_SERIAL_PORTS", "").strip()
    if env:
        return Path(env)
    return _repo_root() / "config" / "serial_ports.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(404, f"配置文件不存在：{path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(409, f"配置文件不可读：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise HTTPException(409, f"配置文件顶层必须是对象：{path}")
    return payload


def _backup_and_write(path: Path, payload: dict[str, Any], suffix: str) -> str:
    """先备份再原子写；返回备份路径（写失败时抛 500）。"""
    backup = path.with_name(path.name + suffix)
    try:
        shutil.copy2(path, backup)
    except OSError:
        backup = None  # 备份失败不阻塞主流程，但要说清楚
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise HTTPException(500, f"写配置失败：{path}（{exc}）") from exc
    return str(backup) if backup else ""


def _find_port(payload: dict[str, Any], port_id: str) -> dict[str, Any] | None:
    for item in payload.get("ports") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == port_id:
            return item
    return None


def _validate_com(value: str) -> str:
    com = str(value or "").strip().upper()
    if not com:
        return ""
    if not _COM_PATTERN.match(com):
        raise HTTPException(422, f"windows_com 必须形如 COM12，收到 {value!r}")
    return com


def _validate_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"{field} 必须是整数，收到 {value!r}") from None
    if not minimum <= number <= maximum:
        raise HTTPException(422, f"{field} 必须在 {minimum}~{maximum} 之间，收到 {number}")
    return number


def _validate_parity(value: Any) -> str:
    parity = str(value or "").strip().upper()
    if parity not in VALID_PARITIES:
        raise HTTPException(422, f"parity 必须是 {'/'.join(VALID_PARITIES)}，收到 {value!r}")
    return parity


def _current_values(bridge_cfg: dict[str, Any], mapping_cfg: dict[str, Any]) -> dict[str, Any]:
    """以桥配置为准取当前值；桥里没有这个口时退回映射文件，再退回默认值。"""
    values = dict(DEFAULTS)
    values.update({"source": "", "bridge_configured": False, "mapping_configured": False})

    bridge_port = _find_port(bridge_cfg, SIMETER_PORT_ID)
    if bridge_port is not None:
        values.update({
            "bridge_configured": True,
            "source": "bridge",
            "windows_com": str(bridge_port.get("windows_com") or "").strip().upper(),
            "baudrate": int(bridge_port.get("baudrate") or DEFAULTS["baudrate"]),
            "bytesize": int(bridge_port.get("bytesize") or DEFAULTS["bytesize"]),
            "parity": str(bridge_port.get("parity") or DEFAULTS["parity"]).strip().upper(),
            "stopbits": int(bridge_port.get("stopbits") or DEFAULTS["stopbits"]),
            "enabled": bool(bridge_port.get("enabled", True)),
        })
    mapping_port = _find_port(mapping_cfg, SIMETER_PORT_ID)
    if mapping_port is not None:
        values["mapping_configured"] = True
        if bridge_port is None:
            values.update({
                "source": "mapping",
                "windows_com": str(mapping_port.get("windows_com") or "").strip().upper(),
                "baudrate": int(mapping_port.get("baudrate") or DEFAULTS["baudrate"]),
                "bytesize": int(mapping_port.get("bytesize") or DEFAULTS["bytesize"]),
                "parity": str(mapping_port.get("parity") or DEFAULTS["parity"]).strip().upper(),
                "stopbits": int(mapping_port.get("stopbits") or DEFAULTS["stopbits"]),
                "enabled": bool(mapping_port.get("enabled", True)),
            })
    if not values["source"]:
        values["source"] = "default"
    return values


def create_simeter_port_router(
    *,
    bridge_config_path: Path | str | None = None,
    mapping_config_path: Path | str | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/simeter-port", tags=["simeter-port"])
    fixed_bridge = Path(bridge_config_path) if bridge_config_path else None
    fixed_mapping = Path(mapping_config_path) if mapping_config_path else None

    def _paths() -> tuple[Path, Path]:
        return (
            fixed_bridge or _default_bridge_config_path(),
            fixed_mapping or _default_mapping_config_path(),
        )

    @router.get("")
    def get_config() -> dict[str, Any]:
        bridge_path, mapping_path = _paths()
        bridge_cfg = _read_json(bridge_path)
        try:
            mapping_cfg = _read_json(mapping_path)
        except HTTPException:
            mapping_cfg = {"ports": []}   # 映射文件缺失不该挡住桥配置的查看
        values = _current_values(bridge_cfg, mapping_cfg)
        values.update({
            "port_id": SIMETER_PORT_ID,
            "defaults": dict(DEFAULTS),
            "common_baudrates": list(COMMON_BAUDRATES),
            "valid_parities": list(VALID_PARITIES),
            "bridge_config": str(bridge_path),
            "mapping_config": str(mapping_path),
        })
        return values

    @router.put("")
    def put_config(payload: SimeterPortPayload) -> dict[str, Any]:
        bridge_path, mapping_path = _paths()
        bridge_cfg = _read_json(bridge_path)

        # 先把要落的字段校验完整，再动文件：任何一项不合法就一个字节都不写。
        changes: dict[str, Any] = {}
        if payload.windows_com is not None:
            changes["windows_com"] = _validate_com(payload.windows_com)
        if payload.baudrate is not None:
            changes["baudrate"] = _validate_int(payload.baudrate, "baudrate", 50, 12_000_000)
        if payload.bytesize is not None:
            changes["bytesize"] = _validate_int(payload.bytesize, "bytesize", 5, 8)
        if payload.parity is not None:
            # PTY 侧不接受 PARENB（桥侧只保证 N），但物理校验位是桥的参数，
            # 模拟电表台架常用偶校验，这里如实落盘交给桥。
            changes["parity"] = _validate_parity(payload.parity)
        if payload.stopbits is not None:
            changes["stopbits"] = _validate_int(payload.stopbits, "stopbits", 1, 3)
        if payload.enabled is not None:
            changes["enabled"] = bool(payload.enabled)
        if not changes:
            raise HTTPException(422, "没有要修改的字段")

        # ---- 1. 桥配置（桥按它开 COM；每秒热重载，1 秒内自生效）----
        bridge_port = _find_port(bridge_cfg, SIMETER_PORT_ID)
        if bridge_port is None:
            raise HTTPException(
                409,
                f"桥配置里没有 {SIMETER_PORT_ID} 口，无法修改；请先在桥配置中建好该口",
            )
        # 换 COM 前做冲突检查：同一 COM 不能同时挂在两个口上，否则桥会把口抢跑。
        new_com = changes.get("windows_com")
        if new_com and new_com != str(bridge_port.get("windows_com") or "").strip().upper():
            for item in bridge_cfg.get("ports") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("id") or "") == SIMETER_PORT_ID:
                    continue
                if str(item.get("windows_com") or "").strip().upper() == new_com:
                    raise HTTPException(
                        409,
                        f"{new_com} 已被端口 {item.get('id')!r} 占用，不能同时给模拟电表用",
                    )
        bridge_port.update(changes)
        bridge_backup = _backup_and_write(bridge_path, bridge_cfg, ".bak-simeter")

        # ---- 2. 工作台映射（按 mapping_id 打开时取参数；缺文件则跳过）----
        mapping_backup = ""
        mapping_note = ""
        try:
            mapping_cfg = _read_json(mapping_path)
        except HTTPException:
            mapping_cfg = None
            mapping_note = f"映射文件不可用，未同步：{mapping_path}"
        if mapping_cfg is not None:
            mapping_port = _find_port(mapping_cfg, SIMETER_PORT_ID)
            if mapping_port is None:
                mapping_note = f"映射文件里没有 {SIMETER_PORT_ID} 口，未同步"
            else:
                # WSL 侧映射的 parity 必须为 N（PTY 不接受 PARENB）；物理校验位
                # 只落在桥配置。这里只同步 COM/波特率/数据位/停止位/启用。
                if "windows_com" in changes:
                    mapping_port["windows_com"] = changes["windows_com"]
                for field in ("baudrate", "bytesize", "stopbits"):
                    if field in changes:
                        mapping_port[field] = changes[field]
                if "enabled" in changes:
                    mapping_port["enabled"] = changes["enabled"]
                mapping_backup = _backup_and_write(mapping_path, mapping_cfg, ".bak-simeter")
                mapping_note = "已同步"

        values = _current_values(bridge_cfg, mapping_cfg or {"ports": []})
        values.update({
            "saved": True,
            "changed": sorted(changes),
            "bridge_backup": bridge_backup,
            "mapping_backup": mapping_backup,
            "mapping_note": mapping_note,
            "reload_note": "桥每秒重载配置，约 1 秒后按新参数重开该口；换 COM 会重建该会话",
            "port_id": SIMETER_PORT_ID,
            "defaults": dict(DEFAULTS),
            "common_baudrates": list(COMMON_BAUDRATES),
            "valid_parities": list(VALID_PARITIES),
            "bridge_config": str(bridge_path),
            "mapping_config": str(mapping_path),
        })
        return values

    return router
