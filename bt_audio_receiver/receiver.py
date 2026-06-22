"""接收器核心：协调后台事件循环、设备监听与连接生命周期。

线程模型
--------
* GUI 运行在主线程（tkinter mainloop）。
* 接收器自起一个后台线程，线程内：初始化 COM(MTA) -> 跑 asyncio 事件循环 ->
  启动 DeviceWatcher。所有 WinRT 调用都在该线程进行，保证 COM 套间亲和性。
* DeviceWatcher 的回调由 WinRT 线程池触发；连接的 StateChanged 同理。这些回调
  只在锁保护下更新设备表，并通过 ``on_event`` 把不可变快照抛给 GUI。
* GUI -> 接收器 的命令（连接/断开/停止）通过 ``call_soon_threadsafe`` 投递到后台
  循环线程，在该线程上创建/取消连接任务，绝不在 GUI 线程直接碰 WinRT。连接任务带
  退避重试且可取消：发起新连接或断开会取消进行中的重试，干净中断退避等待。

``on_event`` 回调可能在任意线程被调用，调用方（GUI）需自行做线程编组
（本项目 GUI 用线程安全队列 + ``after`` 轮询）。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from .backend import Backend, DiscoveredDevice, OpenOutcome
from .i18n import t


class ConnState(Enum):
    IDLE = auto()
    CONNECTING = auto()
    CONNECTED = auto()
    FAILED = auto()
    DISCONNECTED = auto()


class EventKind(Enum):
    DEVICES = auto()        # devices 字段：当前设备快照
    ENUM_DONE = auto()      # 首轮枚举完成
    CONN_STATE = auto()     # conn_state / device / message
    LOG = auto()            # message：人类可读日志
    SUPPORT = auto()        # ok / message：能力检测结果


@dataclass(frozen=True)
class ReceiverEvent:
    kind: EventKind
    message: str = ""
    devices: tuple[DiscoveredDevice, ...] = ()
    conn_state: ConnState | None = None
    device: DiscoveredDevice | None = None
    ok: bool = True


EventCb = Callable[[ReceiverEvent], None]

# OPENED / CLOSED 来自 AudioPlaybackConnectionState
_STATE_OPENED = 1
_STATE_CLOSED = 0

# AudioPlaybackConnectionOpenResultStatus.DeniedBySystem —— 多为持久失败。
_STATUS_DENIED = 2


@dataclass
class _ConnContext:
    device: DiscoveredDevice
    handle: object | None = None


class BluetoothAudioReceiver:
    """管理蓝牙音频接收的发现与连接。线程安全的对外 API。"""

    def __init__(
        self,
        backend: Backend,
        on_event: EventCb,
        *,
        open_timeout: float = 10.0,
        connect_attempts: int = 4,
        retry_backoff: float = 1.0,
        max_backoff: float = 5.0,
    ) -> None:
        self._backend = backend
        self._on_event = on_event
        self._open_timeout = open_timeout
        # A2DP 的 StartAsync/OpenAsync 握手存在时序竞态：手机的 A2DP profile 尚未就绪、
        # 或系统瞬时拒绝时，单次尝试常常失败。带退避的有限重试能把"偶尔连不上"
        # 显著拉回到"基本一次成功"。
        self._connect_attempts = max(1, connect_attempts)
        self._retry_backoff = max(0.0, retry_backoff)
        self._max_backoff = max(0.0, max_backoff)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_error: str | None = None

        self._lock = threading.Lock()
        self._devices: dict[str, DiscoveredDevice] = {}
        self._watcher = None

        self._conn: _ConnContext | None = None
        self._conn_state = ConnState.IDLE
        self._connect_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ 属性
    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------ 事件发射
    def _emit(self, event: ReceiverEvent) -> None:
        try:
            self._on_event(event)
        except Exception:  # noqa: BLE001 - GUI 回调异常绝不能拖垮后台循环
            pass

    def _emit_devices(self) -> None:
        with self._lock:
            snapshot = tuple(sorted(self._devices.values(), key=lambda d: d.name.lower()))
        self._emit(ReceiverEvent(EventKind.DEVICES, devices=snapshot))

    def _emit_conn(self, state: ConnState, message: str, device: DiscoveredDevice | None) -> None:
        self._conn_state = state
        self._emit(ReceiverEvent(EventKind.CONN_STATE, conn_state=state, message=message, device=device))

    def _log(self, message: str) -> None:
        self._emit(ReceiverEvent(EventKind.LOG, message=message))

    # ------------------------------------------------------------ 启停
    def start(self) -> None:
        """启动后台线程、事件循环与设备监听。幂等。"""
        if self.is_running:
            return
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_loop, name="bt-audio-loop", daemon=True)
        self._thread.start()
        # 等待循环就绪（含 watcher 启动）；超时也返回，错误通过事件反馈。
        self._ready.wait(timeout=10.0)
        if self._start_error:
            self._emit(ReceiverEvent(EventKind.SUPPORT, ok=False, message=self._start_error))

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            self._backend.init()
        except Exception as exc:  # noqa: BLE001
            self._start_error = t("receiver.init_failed", exc_type=type(exc).__name__, exc=exc)
            self._ready.set()
            loop.close()
            self._loop = None
            return

        try:
            self._watcher = self._backend.create_watcher(
                self._handle_added,
                self._handle_removed,
                self._handle_updated,
                self._handle_enum_done,
            )
            self._watcher.start()
            self._log(t("receiver.watcher_started"))
        except Exception as exc:  # noqa: BLE001
            self._start_error = t("receiver.watcher_failed", exc_type=type(exc).__name__, exc=exc)
            self._ready.set()
            try:
                self._backend.shutdown()
            except Exception:  # noqa: BLE001
                pass
            loop.close()
            self._loop = None
            return

        self._ready.set()
        try:
            loop.run_forever()
        finally:
            # 收尾：关闭连接、停止监听、释放套间。
            self._cleanup_on_loop()
            try:
                self._backend.shutdown()
            except Exception:  # noqa: BLE001
                pass
            loop.close()
            self._loop = None

    def stop(self) -> None:
        """优雅停止：关闭连接、停止监听、退出循环并 join 线程。幂等。"""
        loop = self._loop
        if loop is None or not self.is_running:
            return
        loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        self._thread = None

    def _cleanup_on_loop(self) -> None:
        if self._conn is not None and self._conn.handle is not None:
            self._backend.close_connection(self._conn.handle)
            self._conn = None
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None

    # -------------------------------------------------- DeviceWatcher 回调
    # 这些方法可能在 WinRT 线程池线程上被调用。
    def _handle_added(self, device_id: str, name: str) -> None:
        with self._lock:
            self._devices[device_id] = DiscoveredDevice(id=device_id, name=name)
        self._log(t("receiver.device_found", name=name))
        self._emit_devices()

    def _handle_removed(self, device_id: str) -> None:
        with self._lock:
            removed = self._devices.pop(device_id, None)
        if removed is not None:
            self._log(t("receiver.device_removed", name=removed.name))
        self._emit_devices()

    def _handle_updated(self, device_id: str) -> None:
        # 仅确保设备仍在表中；名称在 Added 时已记录。
        self._emit_devices()

    def _handle_enum_done(self) -> None:
        with self._lock:
            count = len(self._devices)
        self._emit(ReceiverEvent(EventKind.ENUM_DONE))
        if count == 0:
            self._log(t("receiver.no_devices_hint"))
        else:
            self._log(t("receiver.scan_done", count=count))

    # ----------------------------------------------------------- 连接命令
    def connect(self, device_id: str) -> None:
        loop = self._loop
        if loop is None or not self.is_running:
            self._log(t("receiver.not_started"))
            return
        # 全程在事件循环线程上编组：先取消进行中的连接任务，再起新任务，
        # 这样重试中的退避 sleep 能被干净地取消（cancel 会中断 asyncio.sleep）。
        loop.call_soon_threadsafe(self._start_connect, device_id)

    def disconnect(self) -> None:
        loop = self._loop
        if loop is None or not self.is_running:
            return
        loop.call_soon_threadsafe(self._start_disconnect)

    def refresh(self) -> None:
        """手动重新枚举设备，把软件启动后才连上的手机补进列表。线程安全。"""
        loop = self._loop
        if loop is None or not self.is_running:
            self._log(t("receiver.not_started"))
            return
        loop.call_soon_threadsafe(self._start_refresh)

    def _start_connect(self, device_id: str) -> None:
        loop = self._loop
        if loop is None:
            return
        self._cancel_connect_task()
        self._connect_task = loop.create_task(self._do_connect(device_id))

    def _start_disconnect(self) -> None:
        loop = self._loop
        if loop is None:
            return
        # 取消可能在跑的重试循环，再走断开。
        was_connecting = self._connect_task is not None and not self._connect_task.done()
        self._cancel_connect_task()
        if self._conn is not None and self._conn.handle is not None:
            loop.create_task(self._do_disconnect())
        elif was_connecting:
            # 连接尝试中被用户取消：没有已建立的连接可关，直接给出反馈。
            self._emit_conn(ConnState.IDLE, t("receiver.connect_stopped"), None)

    def _cancel_connect_task(self) -> None:
        task = self._connect_task
        if task is not None and not task.done():
            task.cancel()
        self._connect_task = None

    def _start_refresh(self) -> None:
        loop = self._loop
        if loop is None:
            return
        # 已有刷新在进行就不重复枚举（重复点击/与上次未完成的刷新叠加）。
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = loop.create_task(self._do_refresh())

    async def _do_refresh(self) -> None:
        self._log(t("receiver.refreshing"))
        try:
            found = await self._backend.list_devices()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 枚举失败只提示，不影响后台监听
            self._log(t("receiver.refresh_failed", exc_type=type(exc).__name__, exc=exc))
            return

        new_devices = {d.id: d for d in found}
        # 保留当前已连接设备：即便瞬时枚举没带上它，也不能把正在接收的行从列表抹掉。
        conn = self._conn
        if conn is not None and conn.handle is not None and conn.device.id not in new_devices:
            new_devices[conn.device.id] = conn.device
        with self._lock:
            self._devices = new_devices
            count = len(new_devices)
        self._emit_devices()
        self._log(t("receiver.refresh_done", count=count) if count else t("receiver.no_devices_hint"))

    async def _do_connect(self, device_id: str) -> None:
        with self._lock:
            device = self._devices.get(device_id) or DiscoveredDevice(id=device_id, name=device_id)

        # 已有连接则先断开，避免叠加。
        if self._conn is not None and self._conn.handle is not None:
            await self._do_disconnect(emit=False)

        self._emit_conn(ConnState.CONNECTING, t("receiver.connecting", name=device.name), device)

        last_message = t("receiver.unknown_error")
        denied_retries = 0
        attempts_made = 0
        try:
            for attempt in range(1, self._connect_attempts + 1):
                attempts_made = attempt
                outcome = await self._try_open_once(device_id)
                if outcome.ok:
                    self._conn = _ConnContext(device=device, handle=outcome.handle)
                    msg = t("receiver.connected", name=device.name)
                    self._emit_conn(ConnState.CONNECTED, msg, device)
                    return
                last_message = outcome.message

                # DeniedBySystem(2) 多为持久原因（接收端被其他程序占用 / 系统策略），
                # 官方建议最多延迟重试一次，避免无意义地反复撞墙。其余（超时/未知/
                # 创建失败=手机 A2DP 尚未就绪）都是时序竞态，值得重试。
                if outcome.status == _STATUS_DENIED:
                    denied_retries += 1
                    if denied_retries > 1:
                        break

                if attempt < self._connect_attempts:
                    delay = min(self._retry_backoff * (2 ** (attempt - 1)), self._max_backoff)
                    self._log(
                        t(
                            "receiver.retry",
                            attempt=attempt,
                            total=self._connect_attempts,
                            reason=last_message,
                            delay=delay,
                        )
                    )
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            # 被新的连接请求或断开打断：仅记日志；权威状态由取消方
            # （_start_connect 发 CONNECTING / _start_disconnect 发 IDLE）发出，避免竞态。
            self._log(t("receiver.connect_cancelled", name=device.name))
            raise

        suffix = t("receiver.attempts_suffix", count=attempts_made) if attempts_made > 1 else ""
        self._emit_conn(
            ConnState.FAILED,
            t("receiver.connect_failed", suffix=suffix, reason=last_message),
            device,
        )

    async def _try_open_once(self, device_id: str) -> OpenOutcome:
        # open_connection 内部按正确时序完成：注册状态回调 -> StartAsync 启用
        # -> OpenAsync 打开音频。on_native_state 用于感知远端主动断开。
        try:
            return await self._backend.open_connection(
                device_id, self._open_timeout, self._on_native_state
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return OpenOutcome(False, -1, t("receiver.connect_exception", exc_type=type(exc).__name__, exc=exc))

    async def _do_disconnect(self, *, emit: bool = True) -> None:
        conn = self._conn
        if conn is None or conn.handle is None:
            return
        device = conn.device
        self._backend.close_connection(conn.handle)
        self._conn = None
        if emit:
            self._emit_conn(ConnState.DISCONNECTED, t("receiver.disconnected", name=device.name), device)

    def _on_native_state(self, state_value: int) -> None:
        # 该回调由 WinRT 线程池线程触发。把对 _conn 的读写编组回事件循环线程，
        # 与 _do_connect/_do_disconnect 串行化，避免竞态。
        loop = self._loop
        if loop is None:
            self._handle_native_state(state_value)
            return
        loop.call_soon_threadsafe(self._handle_native_state, state_value)

    def _handle_native_state(self, state_value: int) -> None:
        # 在事件循环线程上执行。仅在我们认为已连接但底层变为 CLOSED 时上报断开。
        if state_value == _STATE_CLOSED and self._conn is not None:
            device = self._conn.device
            self._conn = None
            self._emit_conn(ConnState.DISCONNECTED, t("receiver.closed_by_remote", name=device.name), device)
        elif state_value == _STATE_OPENED:
            self._log(t("receiver.audio_opened"))
