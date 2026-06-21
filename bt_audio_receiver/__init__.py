"""蓝牙音频接收器 (Bluetooth Audio Receiver).

让 Windows 电脑作为蓝牙 A2DP 音频接收端（Sink），接收并播放手机串流过来的媒体声音。

核心基于 Windows 官方 WinRT API ``Windows.Media.Audio.AudioPlaybackConnection``。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.1.0"
