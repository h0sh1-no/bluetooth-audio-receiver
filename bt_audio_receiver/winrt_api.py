"""WinRT 适配层：集中处理 ``Windows.Media.Audio`` 投影的所有细节。

为什么需要这一层：

* PyWinRT (``winrt-*`` 包) 把 WinRT 的**重载方法**投影成不同名字的独立方法，
  例如 ``DeviceInformation.FindAllAsync(String)`` 变成
  ``find_all_async_aqs_filter``、``CreateWatcher(String)`` 变成
  ``create_watcher_aqs_filter``。这些带后缀的方法通过 ``__getattr__`` 动态解析，
  不会出现在 ``dir()`` 里，直接用原名 + 字符串参数会抛 ``Invalid parameter count``。
  本模块把正确的调用方式固定下来，并对外暴露稳定的函数名。
* 在非 Windows 环境或缺包时，导入不应直接崩溃——用 ``WINRT_AVAILABLE`` 标记，
  让 GUI 能给出友好提示，并保证本模块在缺少 winrt 组件时也能安全导入。

参考：``AudioPlaybackConnection`` 是微软官方让 PC 作为蓝牙音频接收端的 API
（Windows 10 1809+）。
"""

from __future__ import annotations

from typing import Any

from .i18n import t

WINRT_AVAILABLE: bool = False
IMPORT_ERROR: str | None = None

# 这些名字在导入成功后被赋值；失败时保持 None，调用方需先检查 WINRT_AVAILABLE。
_runtime: Any = None
_ApartmentType: Any = None
AudioPlaybackConnection: Any = None
DeviceInformation: Any = None

try:  # 运行环境相关：导入失败即降级为"不支持"，由 WINRT_AVAILABLE 标记
    import winrt.runtime as _runtime
    from winrt.runtime import ApartmentType as _ApartmentType
    from winrt.windows.devices.enumeration import DeviceInformation
    from winrt.windows.media.audio import AudioPlaybackConnection

    WINRT_AVAILABLE = True
except Exception as exc:  # noqa: BLE001 - 任何导入失败都降级为"不支持"
    IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# 能力检测
# ---------------------------------------------------------------------------
def is_supported() -> tuple[bool, str]:
    """返回 (是否支持, 原因说明)。

    不支持的常见原因：非 Windows、缺少 winrt 包、Windows 版本过低导致
    ``AudioPlaybackConnection`` 不存在或缺少重载方法。
    """
    if not WINRT_AVAILABLE:
        return False, t("winrt.import_failed", error=IMPORT_ERROR)
    if not hasattr(AudioPlaybackConnection, "get_device_selector"):
        return False, t("winrt.no_audio_playback")
    if not hasattr(DeviceInformation, "find_all_async_aqs_filter"):
        return False, t("winrt.no_find_all")
    if not hasattr(DeviceInformation, "create_watcher_aqs_filter"):
        return False, t("winrt.no_watcher")
    return True, t("winrt.supported")


# ---------------------------------------------------------------------------
# 线程 / COM 套间
# ---------------------------------------------------------------------------
def init_apartment() -> None:
    """在当前线程初始化多线程 COM 套间（MTA）。WinRT 调用前必须执行一次。"""
    _runtime.init_apartment(_ApartmentType.MULTI_THREADED)


def uninit_apartment() -> None:
    """释放当前线程的 COM 套间。"""
    _runtime.uninit_apartment()


# ---------------------------------------------------------------------------
# 设备发现
# ---------------------------------------------------------------------------
def get_audio_selector() -> str:
    """返回用于发现"可作为音频源的已配对蓝牙设备"的 AQS 选择器字符串。"""
    return AudioPlaybackConnection.get_device_selector()


def find_audio_devices(selector: str) -> Any:
    """返回 IAsyncOperation；await 后得到 DeviceInformationCollection。"""
    return DeviceInformation.find_all_async_aqs_filter(selector)


def create_audio_watcher(selector: str) -> Any:
    """创建监听音频源设备上下线的 DeviceWatcher。"""
    return DeviceInformation.create_watcher_aqs_filter(selector)


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------
def try_create_connection(device_id: str) -> Any:
    """按设备 id 创建 AudioPlaybackConnection；失败返回 None。"""
    return AudioPlaybackConnection.try_create_from_id(device_id)


# 打开结果状态码 -> 中文说明
# 对应 AudioPlaybackConnectionOpenResultStatus：Success / RequestTimedOut /
# DeniedBySystem / UnknownFailure。超时与未知多为 A2DP 握手时序竞态（可重试），
# 被系统拒绝多为持久原因（接收端被占用 / 系统策略 / 权限）。
def describe_open_status(status_value: int) -> str:
    mapping = {
        0: t("open_status.success"),
        1: t("open_status.timeout"),
        2: t("open_status.denied"),
        3: t("open_status.unknown"),
    }
    return mapping.get(status_value, t("open_status.code", code=status_value))
