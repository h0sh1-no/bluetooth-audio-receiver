"""默认输出设备的音量/静音控制 + 当前混音格式只读查询（基于 Core Audio / pycaw）。

为什么需要这一层：本应用用 ``AudioPlaybackConnection`` 让 Windows 把手机 A2DP
音频渲染到“系统默认输出设备”，应用本身拿不到音频样本，因此音量只能在系统端点
级别调节（``IAudioEndpointVolume`` 的总音量/静音），会同时作用于该设备上的所有
声音。采样率等输出格式是设备级系统设置，本模块仅做只读展示
（``IAudioClient.GetMixFormat``）。

与 :mod:`winrt_api` 一样：导入失败（非 Windows / 缺 pycaw / 缺 comtypes）时降级，
由 ``AUDIO_CONTROL_AVAILABLE`` 标记，GUI 据此禁用相关控件并给出提示。
"""

from __future__ import annotations

import threading
from ctypes import c_void_p, cast, windll
from dataclasses import dataclass
from typing import Any

AUDIO_CONTROL_AVAILABLE: bool = False
IMPORT_ERROR: str | None = None

# 这些名字在导入成功后被赋值；失败时保持 None，调用方需先检查 AUDIO_CONTROL_AVAILABLE。
_comtypes: Any = None
_CLSCTX_ALL: Any = None
_AudioUtilities: Any = None
_IAudioClient: Any = None

try:  # 运行环境相关：导入失败即降级为“不支持”，由 AUDIO_CONTROL_AVAILABLE 标记
    import comtypes as _comtypes
    from comtypes import CLSCTX_ALL as _CLSCTX_ALL
    from pycaw.api.audioclient import IAudioClient as _IAudioClient
    from pycaw.pycaw import AudioUtilities as _AudioUtilities

    AUDIO_CONTROL_AVAILABLE = True
except Exception as exc:  # noqa: BLE001 - 任何导入失败都降级为“不支持”
    IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class OutputInfo:
    """默认输出设备的一次快照。"""

    name: str
    volume: float        # 0.0–1.0
    mute: bool
    sample_rate: int     # Hz；0 表示未知
    bits: int            # 位深；0 表示未知
    channels: int        # 声道数；0 表示未知


_com_state = threading.local()


def _ensure_com() -> None:
    """在当前线程初始化一次 COM。CoInitialize 是按线程生效的，故用线程局部状态
    记录，避免“主线程已初始化”的全局标记让其它线程跳过初始化。重复调用无害。"""
    if getattr(_com_state, "ready", False):
        return
    try:
        _comtypes.CoInitialize()
    except Exception:  # noqa: BLE001 - 已初始化 / 套间冲突均忽略
        pass
    _com_state.ready = True


class OutputController:
    """缓存默认输出设备的端点音量；设备切换或句柄失效时自动重取。

    所有方法都设计为“失败即安全返回”，绝不向上抛异常——音频控制对主功能（接收
    音频）非必需，任何故障都不应影响连接流程。
    """

    def __init__(self) -> None:
        self._device: Any = None      # pycaw AudioDevice
        self._endpoint: Any = None    # IAudioEndpointVolume

    @staticmethod
    def available() -> bool:
        return AUDIO_CONTROL_AVAILABLE

    # ---------------------------------------------------------------- 内部
    def _endpoint_now(self) -> Any:
        if self._endpoint is None:
            _ensure_com()
            self._device = _AudioUtilities.GetSpeakers()
            self._endpoint = self._device.EndpointVolume
        return self._endpoint

    def _invalidate(self) -> None:
        self._device = None
        self._endpoint = None

    def _retry(self, action: str, *args: Any) -> Any:
        """执行端点操作；首次失败则重取设备再试一次。失败返回 None。"""
        for attempt in (1, 2):
            try:
                return getattr(self._endpoint_now(), action)(*args)
            except Exception:  # noqa: BLE001 - 设备拔出/默认设备切换会使句柄失效
                self._invalidate()
                if attempt == 2:
                    return None
        return None

    # ---------------------------------------------------------------- 音量/静音
    def get_volume(self) -> float | None:
        if not AUDIO_CONTROL_AVAILABLE:
            return None
        v = self._retry("GetMasterVolumeLevelScalar")
        return None if v is None else float(v)

    def set_volume(self, scalar: float) -> bool:
        if not AUDIO_CONTROL_AVAILABLE:
            return False
        scalar = max(0.0, min(1.0, float(scalar)))
        # SetMasterVolumeLevelScalar(scalar, pguidEventContext) —— 事件上下文传 None。
        return self._retry("SetMasterVolumeLevelScalar", scalar, None) is not None

    def get_mute(self) -> bool | None:
        if not AUDIO_CONTROL_AVAILABLE:
            return None
        m = self._retry("GetMute")
        return None if m is None else bool(m)

    def set_mute(self, mute: bool) -> bool:
        if not AUDIO_CONTROL_AVAILABLE:
            return False
        return self._retry("SetMute", int(bool(mute)), None) is not None

    # ---------------------------------------------------------------- 输出格式（只读）
    def get_format(self) -> tuple[int, int, int] | None:
        """返回默认输出设备当前共享模式混音格式 (采样率Hz, 位深, 声道)；失败返回 None。"""
        if not AUDIO_CONTROL_AVAILABLE:
            return None
        try:
            _ensure_com()
            dev = self._device or _AudioUtilities.GetSpeakers()
            self._device = dev
            # Activate 已按 IID 返回引用计数正确的 COM 指针；用 QueryInterface 取得
            # 强类型接口（会正确 AddRef）。切勿用 cast()——那会凭空多出一个不带 AddRef
            # 的包装，GC 时对同一对象 Release 两次，导致过度释放/访问冲突。
            iface = dev._dev.Activate(_IAudioClient._iid_, _CLSCTX_ALL, None)
            client = iface.QueryInterface(_IAudioClient)
            fmt_ptr = client.GetMixFormat()
            wf = fmt_ptr.contents
            result = (int(wf.nSamplesPerSec), int(wf.wBitsPerSample), int(wf.nChannels))
            # GetMixFormat 分配的 WAVEFORMATEX 由调用方负责释放。
            try:
                windll.ole32.CoTaskMemFree(cast(fmt_ptr, c_void_p))
            except Exception:  # noqa: BLE001
                pass
            return result
        except Exception:  # noqa: BLE001
            self._invalidate()
            return None

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> OutputInfo | None:
        """一次性读取设备名 + 音量 + 静音 + 格式。任一关键项失败返回 None。"""
        if not AUDIO_CONTROL_AVAILABLE:
            return None
        try:
            _ensure_com()
            dev = _AudioUtilities.GetSpeakers()
            self._device = dev
            self._endpoint = dev.EndpointVolume
            name = str(dev.FriendlyName or "")
            volume = float(self._endpoint.GetMasterVolumeLevelScalar())
            mute = bool(self._endpoint.GetMute())
        except Exception:  # noqa: BLE001
            self._invalidate()
            return None
        rate = bits = channels = 0
        fmt = self.get_format()
        if fmt is not None:
            rate, bits, channels = fmt
        return OutputInfo(name=name, volume=volume, mute=mute,
                          sample_rate=rate, bits=bits, channels=channels)
