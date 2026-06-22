"""后端抽象：把对 WinRT 的具体调用与接收器的状态机/线程逻辑解耦。

``Backend`` 协议定义接收器需要的最小操作集；``WinRTBackend`` 是基于 WinRT 的
真实实现。把后端做成抽象，使接收器的状态机/线程逻辑与具体 WinRT 调用解耦，
便于替换或扩展不同实现。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from . import winrt_api
from .i18n import t


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DiscoveredDevice:
    """被发现的可作为音频源的蓝牙设备。"""

    id: str
    name: str


@dataclass
class OpenOutcome:
    """打开音频连接的结果。"""

    ok: bool
    status: int
    message: str
    handle: Any | None = None  # 成功时为底层连接对象（用于后续 start/close）


# 监听器回调签名：
#   on_added(device_id, name) / on_removed(device_id) / on_updated(device_id)
#   on_enum_completed()
AddedCb = Callable[[str, str], None]
RemovedCb = Callable[[str], None]
UpdatedCb = Callable[[str], None]
EnumDoneCb = Callable[[], None]
StateChangedCb = Callable[[int], None]


# ---------------------------------------------------------------------------
# 协议
# ---------------------------------------------------------------------------
class WatcherHandle(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...


class Backend(Protocol):
    """接收器依赖的后端能力。所有方法都在接收器的事件循环线程上被调用。"""

    def init(self) -> None: ...
    def shutdown(self) -> None: ...

    def create_watcher(
        self,
        on_added: AddedCb,
        on_removed: RemovedCb,
        on_updated: UpdatedCb,
        on_enum_completed: EnumDoneCb,
    ) -> WatcherHandle: ...

    async def list_devices(self) -> list[DiscoveredDevice]: ...

    async def open_connection(
        self, device_id: str, timeout: float, on_state: StateChangedCb | None
    ) -> OpenOutcome: ...

    def close_connection(self, handle: Any) -> None: ...


# ---------------------------------------------------------------------------
# 真实实现
# ---------------------------------------------------------------------------
class _WinRTWatcherHandle:
    def __init__(self, watcher: Any, tokens: list[Any], handlers: list[Any]) -> None:
        self._watcher = watcher
        self._tokens = tokens
        self._handlers = handlers  # 持有引用，避免委托被 GC

    def start(self) -> None:
        self._watcher.start()

    def stop(self) -> None:
        try:
            self._watcher.stop()
        except Exception:  # noqa: BLE001 - 停止时设备已拔出等情况无需中断
            pass


class WinRTBackend:
    """基于 ``Windows.Media.Audio.AudioPlaybackConnection`` 的真实后端。"""

    def __init__(self) -> None:
        # 保活已注册的状态回调委托：WinRT 投影对象没有 __dict__，无法在其上挂属性，
        # 因此引用必须存在本对象里，避免委托被 GC 后回调丢失。
        self._state_handlers: list[Any] = []

    def init(self) -> None:
        winrt_api.init_apartment()

    def shutdown(self) -> None:
        winrt_api.uninit_apartment()

    def create_watcher(
        self,
        on_added: AddedCb,
        on_removed: RemovedCb,
        on_updated: UpdatedCb,
        on_enum_completed: EnumDoneCb,
    ) -> _WinRTWatcherHandle:
        selector = winrt_api.get_audio_selector()
        watcher = winrt_api.create_audio_watcher(selector)

        # DeviceInformation(Added) 带 name；DeviceInformationUpdate(Removed/Updated) 只有 id。
        def _added(_sender: Any, info: Any) -> None:
            on_added(info.id, info.name or info.id)

        def _removed(_sender: Any, upd: Any) -> None:
            on_removed(upd.id)

        def _updated(_sender: Any, upd: Any) -> None:
            on_updated(upd.id)

        def _enum_done(_sender: Any, _args: Any) -> None:
            on_enum_completed()

        handlers = [_added, _removed, _updated, _enum_done]
        tokens = [
            watcher.add_added(_added),
            watcher.add_removed(_removed),
            watcher.add_updated(_updated),
            watcher.add_enumeration_completed(_enum_done),
        ]
        return _WinRTWatcherHandle(watcher, tokens, handlers)

    async def list_devices(self) -> list[DiscoveredDevice]:
        """一次性枚举当前所有可作为音频源的已配对蓝牙设备。

        DeviceWatcher 只在创建那一刻起监听增删；软件启动后才连上的手机有时
        不会触发 Added。手动刷新时用 ``FindAllAsync`` 重新做一次完整枚举，
        把这类"漏网"的设备补进来。
        """
        selector = winrt_api.get_audio_selector()
        collection = await winrt_api.find_audio_devices(selector)
        return [DiscoveredDevice(id=info.id, name=info.name or info.id) for info in collection]

    async def open_connection(
        self, device_id: str, timeout: float, on_state: StateChangedCb | None = None
    ) -> OpenOutcome:
        conn = winrt_api.try_create_connection(device_id)
        if conn is None:
            return OpenOutcome(False, -1, t("backend.create_failed"))

        # 在启用之前注册状态回调，确保能收到 OPENED/CLOSED 变化。
        reg: tuple[Any, Any] | None = None
        if on_state is not None:
            reg = self._attach_state(conn, on_state)

        # 关键时序（依据微软官方文档）：必须先 StartAsync 启用连接，通知系统
        # “允许来自该远端设备的传入音频连接”；否则随后的 OpenAsync 会被系统拒绝
        # （DeniedBySystem / ERROR_INVALID_STATE 0x8007139F），手机端也会一直停留在
        # “正在连接中”。启用成功后再 OpenAsync 打开音频流。
        try:
            async with asyncio.timeout(timeout):
                await conn.start_async()
        except TimeoutError:
            return self._fail_open(conn, reg, 1, t("backend.start_timeout"))
        # 注意：不捕获 CancelledError —— 外层真正取消时应让其向上传播；
        # 但取消时必须清理本次注册的回调与连接对象，避免泄漏 / 误触发。
        except asyncio.CancelledError:
            self._discard(conn, reg)
            raise

        try:
            async with asyncio.timeout(timeout):
                result = await conn.open_async()
        except TimeoutError:
            return self._fail_open(conn, reg, 1, winrt_api.describe_open_status(1))
        except asyncio.CancelledError:
            self._discard(conn, reg)
            raise

        status_val = int(result.status)
        message = winrt_api.describe_open_status(status_val)
        if status_val != 0:
            ext = getattr(result, "extended_error", None)
            if ext is not None:
                message = f"{message}{t("backend.hresult_suffix", code=ext)}"
            return self._fail_open(conn, reg, status_val, message)
        return OpenOutcome(True, 0, message, handle=conn)

    def close_connection(self, handle: Any) -> None:
        self._safe_close(handle)
        # 本应用同一时刻只有一条连接且串行重连，关闭时清空回调引用，避免无界增长。
        self._state_handlers.clear()

    def _fail_open(self, conn: Any, reg: tuple[Any, Any] | None, status: int, message: str) -> OpenOutcome:
        """单次连接尝试失败的统一收尾：关闭连接并摘除其状态回调。

        关键：必须摘除本次失败连接的 StateChanged 回调。否则在带重试的场景下，
        被丢弃连接在 Close 时仍可能触发 CLOSED 事件，若之后某次重试成功，
        这个残留回调会误把成功的连接判定为"已断开"。
        """
        self._discard(conn, reg)
        return OpenOutcome(False, status, message)

    def _discard(self, conn: Any, reg: tuple[Any, Any] | None) -> None:
        if reg is not None:
            handler, token = reg
            try:
                conn.remove_state_changed(token)
            except Exception:  # noqa: BLE001 - 投影可能不支持/已失效，忽略
                pass
            try:
                self._state_handlers.remove(handler)
            except ValueError:
                pass
        self._safe_close(conn)

    @staticmethod
    def _safe_close(conn: Any) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 设备已断开时 close 可能抛出，忽略
            pass

    def _attach_state(self, conn: Any, cb: StateChangedCb) -> tuple[Any, Any]:
        def _on_state(sender: Any, _args: Any) -> None:
            # 自校验保活集合：本回调一旦被丢弃（失败重试 / 连接已关闭）就不再转发。
            # 这样即便投影不支持 remove_state_changed，被丢弃连接在 Close 时残留触发的
            # CLOSED 事件也不会误把后续成功的连接判定为"已断开"。
            if _on_state not in self._state_handlers:
                return
            try:
                cb(int(sender.state))
            except Exception:  # noqa: BLE001
                pass

        # 引用存在 backend 上保活，避免委托被 GC；返回 (handler, token) 以便失败时摘除。
        self._state_handlers.append(_on_state)
        token = conn.add_state_changed(_on_state)
        return _on_state, token
