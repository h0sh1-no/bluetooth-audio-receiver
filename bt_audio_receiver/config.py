"""持久化设置：把用户偏好存到 ``%APPDATA%/BluetoothAudioReceiver/config.json``。

设计目标
--------
* **跨平台兜底**：Windows 用 ``%APPDATA%``，其他平台退化到 ``~/.config``，
  使本模块在非 Windows 环境导入也不至于失败。
* **容错**：配置文件缺失、损坏、字段多/少都不应崩溃——读不到就用默认值，
  并只接受已知字段（忽略未知键，避免旧/新版本互相污染）。
* **原子写**：先写临时文件再 ``os.replace``，避免写到一半进程被杀导致配置损坏。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

APP_DIR_NAME = "BluetoothAudioReceiver"
CONFIG_FILE_NAME = "config.json"


@dataclass
class Settings:
    """用户可持久化的偏好。新增字段务必给默认值，保证旧配置文件可平滑升级。"""

    # 发现新设备后自动接受连接（免去手动点击）。
    auto_connect: bool = True
    # 连接被远端意外断开时自动重连（手动断开不会触发）。
    auto_reconnect: bool = True
    # 记住的优先设备 id：自动连接时优先尝试它（""=未设置）。
    preferred_device_id: str = ""
    preferred_device_name: str = ""
    # 启动即最小化到托盘。
    start_minimized: bool = False
    # 连接成功时弹出托盘通知。
    notify_on_connect: bool = True
    # 界面语言：zh-CN / en；空字符串表示跟随系统区域。
    language: str = ""
    # 单次连接的最大尝试次数（含首次）。A2DP 握手有时序竞态，重试能显著提升成功率。
    connect_attempts: int = 4
    # 重试退避基准秒数（指数退避：base, 2*base, 4*base … 上限见 receiver）。
    retry_backoff: float = 0.8

    def sanitized(self) -> Settings:
        """收敛到安全范围，防止手改配置写入非法值导致行为异常。"""
        attempts = self.connect_attempts if isinstance(self.connect_attempts, int) else 4
        backoff = self.retry_backoff if isinstance(self.retry_backoff, (int, float)) else 0.8
        return Settings(
            auto_connect=bool(self.auto_connect),
            auto_reconnect=bool(self.auto_reconnect),
            preferred_device_id=str(self.preferred_device_id or ""),
            preferred_device_name=str(self.preferred_device_name or ""),
            start_minimized=bool(self.start_minimized),
            notify_on_connect=bool(self.notify_on_connect),
            language=str(self.language or ""),
            connect_attempts=max(1, min(int(attempts), 10)),
            retry_backoff=max(0.0, min(float(backoff), 10.0)),
        )


def config_dir() -> Path:
    """返回配置目录（自动创建）。Windows: %APPDATA%；其他: ~/.config。"""
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / ".config"
    path = base / APP_DIR_NAME
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 极端情况下（只读盘）退化到临时目录，至少不崩。
        path = Path(tempfile.gettempdir()) / APP_DIR_NAME
        path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return config_dir() / CONFIG_FILE_NAME


def _known_fields() -> set[str]:
    return {f.name for f in fields(Settings)}


def load(path: Path | None = None) -> Settings:
    """读取配置；任何异常都退化为默认值，绝不抛出。"""
    p = path or config_path()
    try:
        raw: Any = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(raw, dict):
        return Settings()
    known = _known_fields()
    filtered = {k: v for k, v in raw.items() if k in known}
    try:
        return Settings(**filtered).sanitized()
    except (TypeError, ValueError):
        return Settings()


def save(settings: Settings, path: Path | None = None) -> bool:
    """原子写入配置；失败返回 False（不抛出，配置丢失不应拖垮程序）。"""
    p = path or config_path()
    data = json.dumps(asdict(settings.sanitized()), ensure_ascii=False, indent=2)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp_name, p)
        finally:
            # 若 replace 失败，清掉临时文件。
            if os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
        return True
    except OSError:
        return False
