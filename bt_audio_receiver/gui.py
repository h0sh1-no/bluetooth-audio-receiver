"""tkinter 图形界面（主流布局：顶部状态条 + 设备列表 + 底部状态栏）。

界面与后台接收器通过线程安全队列解耦：接收器在任意线程把事件投入队列，
GUI 用 ``after`` 周期性排空队列并在主线程更新控件，避免跨线程操作 Tk。

布局
----
* 顶部 header：应用标题（含图标）+ 连接状态"胶囊"（带色徽标）。
* 顶部工具栏：设置入口 + 打开蓝牙设置（均带图标）。
* 中部：设备列表（两列：设备名 / 状态，行首带设备/首选图标）+ 主操作按钮 + 常驻运行日志。
* 独立设置窗口：界面语言、连接选项、音量/静音、输出格式（由工具栏“设置”唤出）。
* 底部 status bar：当前连接状态详情（带色圆点）。
图标由开源 Tabler Icons（MIT）渲染为 PNG，见 assets/make_icons.py。

可靠性策略（修复"不是每次都能成功播放"）
-----------------------------------------
1. 接收器层：单次连接内部带退避重试（吸收 A2DP 握手时序竞态）。
2. 界面层（本文件）：自动连接不再"每台设备只试一次"——失败后带冷却地重新尝试，
   直到达到上限；连接被远端意外断开时自动重连；用户手动断开则不再自动重连，
   直到该设备重新出现或用户手动连接。
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import scrolledtext, ttk

try:
    import pystray
    from PIL import Image as PILImage

    _TRAY_AVAILABLE = True
except Exception:  # noqa: BLE001 - 缺少 pystray/Pillow 时退化为普通关闭
    _TRAY_AVAILABLE = False

from . import audio_output, config, winrt_api
from .i18n import available_languages, get_language, init_from_settings, set_language, t
from .backend import DiscoveredDevice, WinRTBackend
from .receiver import (
    BluetoothAudioReceiver,
    ConnState,
    EventKind,
    ReceiverEvent,
)


def asset_path(name: str) -> str:
    """定位 assets 资源；兼容源码运行与 PyInstaller 冻结（_MEIPASS）。"""
    if getattr(sys, "frozen", False):
        base = sys._MEIPASS  # type: ignore[attr-defined]
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "assets", name)


# —— 配色：暖奶油底 + 珊瑚强调 + 暖炭灰文字——
_BG = "#F0EEE6"               # 主背景：暖奶油
_SURFACE = "#FFFFFF"          # 卡片 / 设备列表 / 日志：白
_BAND = "#E8E3D7"            # 顶部工具栏 / 底部状态栏：略深奶油
_BAND_ACTIVE = "#DED9CC"      # 工具栏按钮悬停
_TROUGH = "#DED9CC"           # 滑块凹槽
_TEXT = "#2B2A27"            # 主文字：暖近黑
_HINT = "#73726C"            # 次要文字：暖灰
_ACCENT = "#D97757"          # 珊瑚：主操作 / 选中 / 扫描
_ACCENT_ACTIVE = "#C15F3C"    # 珊瑚加深：悬停 / 按下
_ACCENT_DISABLED = "#E6C3B4"  # 主操作按钮禁用态

_STATUS_COLORS = {
    "idle": "#6E6C64",        # 暖灰
    "scan": _ACCENT,          # 珊瑚（扫描中 / 已发现）
    "connecting": "#D98A3D",  # 暖琥珀
    "connected": "#3C8A57",   # 暖绿
    "failed": "#C0392B",      # 暖红
    "disconnected": "#D98A3D",
}

_FONT_ZH = "Microsoft YaHei UI"
_FONT_EN = "Segoe UI"


def _ui_font() -> str:
    return _FONT_EN if get_language() == "en" else _FONT_ZH

# 自动连接策略参数。
_AUTO_TICK_MS = 1500          # 周期性重新评估自动连接的间隔
_AUTO_MAX_ATTEMPTS = 6        # 每台设备在场期间的最大自动连接轮数
_AUTO_COOLDOWN_S = 4.0        # 一轮自动连接失败后的冷却时间
_AUDIO_TICK_MS = 1500         # 周期刷新输出设备音量/格式显示的间隔


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self._settings = config.load()
        init_from_settings(self._settings.language or None)
        self._settings.language = get_language()

        self.title(t("app.title"))
        self.geometry("700x720")        # 初始占位；构建后由 _fit_to_content 按内容收尾
        self.minsize(600, 440)
        self.configure(bg=_BG)
        self._apply_icon()

        self._events: queue.Queue[ReceiverEvent] = queue.Queue()
        self._ui_cmds: queue.Queue[str] = queue.Queue()  # 托盘线程 -> 主线程命令
        self._receiver: BluetoothAudioReceiver | None = None
        self._conn_state: ConnState | None = None

        # 自动连接簿记：
        self._auto_attempts: dict[str, int] = {}     # 设备 id -> 已尝试轮数
        self._auto_next: dict[str, float] = {}       # 设备 id -> 下次可尝试的 monotonic 时刻
        self._auto_suppressed: set[str] = set()      # 用户手动断开、暂不自动重连的设备
        self._connecting_id: str | None = None       # 当前正在连接的设备 id
        self._connected_id: str | None = None        # 当前已连接的设备 id
        self._user_disconnecting = False             # 标记本次断开是否为用户主动

        # 音频输出（系统默认输出设备的总音量/静音 + 只读格式显示）
        self._audio = audio_output.OutputController()
        self._last_output_info: audio_output.OutputInfo | None = None
        self._vol_dragging = False                   # 用户正在拖动音量滑块
        self._syncing_vol = False                    # 正在用系统值回填滑块（抑制回写）
        self._closing = False                        # 退出中：周期回调据此停止重排，避免销毁后报错

        self._tray_icon = None
        self._tray_notified = False

        self._init_styles()
        self._build_ui()
        self._fit_to_content()       # 初始尺寸按内容收尾，保证日志区完整显示

        supported, reason = winrt_api.is_supported()
        if not supported:
            self._set_status("failed", t("status.unsupported"))
            self._append_log(t("log.unsupported_env", reason=reason))
            self._append_log(t("log.winrt_requirement"))
            self._btn_connect.config(state=tk.DISABLED)
            self._btn_disconnect.config(state=tk.DISABLED)
        else:
            self._start_receiver()

        self._setup_tray()
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.bind("<Unmap>", self._on_unmap)
        self.after(80, self._drain_events)
        self.after(_AUTO_TICK_MS, self._auto_tick)
        self.after(300, self._refresh_audio_output)
        if self._settings.start_minimized:
            self.after(250, self._start_minimized)

    def _apply_icon(self) -> None:
        try:
            self.iconbitmap(asset_path("app.ico"))
        except Exception:  # noqa: BLE001 - 图标缺失不影响功能
            pass

    def _load_icons(self) -> dict[str, tk.PhotoImage]:
        """加载 assets/icons 下的 PNG 图标（由开源 Tabler Icons 渲染，见 assets/make_icons.py）。
        引用需常驻以防被 GC；缺失则静默跳过，退化为纯文字。"""
        icons: dict[str, tk.PhotoImage] = {}
        for key in ("headphones", "settings", "bluetooth", "device", "device_pref", "star"):
            try:
                icons[key] = tk.PhotoImage(master=self, file=asset_path(f"icons/icon_{key}.png"))
            except Exception:  # noqa: BLE001 - 图标缺失不影响功能
                pass
        return icons

    def _init_styles(self) -> None:
        style = ttk.Style(self)
        # clam 主题可自定义颜色，便于做主操作按钮强调与统一留白。
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=_BG)
        style.configure("Card.TFrame", background=_SURFACE, relief="flat")
        style.configure("TLabel", background=_BG, foreground=_TEXT, font=(_ui_font(), 9))
        style.configure("Hint.TLabel", background=_BG, foreground=_HINT, font=(_ui_font(), 9))
        style.configure("TButton", font=(_ui_font(), 9), padding=6)
        style.configure("Accent.TButton", font=(_ui_font(), 9, "bold"), padding=6,
                        foreground="#ffffff", background=_ACCENT)
        style.map("Accent.TButton",
                  background=[("active", _ACCENT_ACTIVE), ("disabled", _ACCENT_DISABLED)],
                  foreground=[("disabled", "#F5EDE8")])
        # 顶部工具栏：略深奶油底 + 扁平按钮
        style.configure("Toolbar.TFrame", background=_BAND)
        style.configure("Toolbar.TLabel", background=_BAND)
        style.configure("Toolbar.TButton", font=(_ui_font(), 9), padding=(10, 4))
        style.map("Toolbar.TButton", background=[("active", _BAND_ACTIVE)])
        style.configure("TCheckbutton", background=_BG, foreground=_TEXT, font=(_ui_font(), 9))
        style.map("TCheckbutton", background=[("active", _BG)])
        # 设备列表 / 设置分区的 LabelFrame 随主题
        style.configure("TLabelframe", background=_BG, bordercolor="#DCD8CB")
        style.configure("TLabelframe.Label", background=_BG, foreground=_HINT)
        # 下拉框（语言）与音量滑块
        style.map("TCombobox", fieldbackground=[("readonly", _SURFACE)],
                  foreground=[("readonly", _TEXT)])
        style.configure("Horizontal.TScale", background=_BG, troughcolor=_TROUGH)
        style.configure("Treeview", font=(_ui_font(), 10), rowheight=28,
                        background=_SURFACE, fieldbackground=_SURFACE, foreground=_TEXT)
        style.map("Treeview",
                  background=[("selected", _ACCENT)], foreground=[("selected", "#ffffff")])
        style.configure("Treeview.Heading", font=(_ui_font(), 9, "bold"))

    # ----------------------------------------------------------- 系统托盘
    def _setup_tray(self) -> None:
        """创建系统托盘图标并在后台线程运行；不可用时静默退化。"""
        if not _TRAY_AVAILABLE:
            return
        try:
            image = PILImage.open(asset_path("logo.png"))
        except Exception:  # noqa: BLE001
            return
        # 菜单回调在 pystray 线程触发，只投递命令到队列，由主线程执行。
        menu = pystray.Menu(
            pystray.MenuItem(t("tray.show"), lambda *_: self._ui_cmds.put("show"), default=True),
            pystray.MenuItem(t("tray.quit"), lambda *_: self._ui_cmds.put("quit")),
        )
        self._tray_icon = pystray.Icon("bt_audio_receiver", image, t("app.name"), menu)
        threading.Thread(target=self._tray_icon.run, name="tray", daemon=True).start()

    def _notify(self, message: str, title: str | None = None) -> None:
        """弹出托盘通知；无托盘时静默。"""
        if title is None:
            title = t("app.name")
        if self._tray_icon is None:
            return
        try:
            self._tray_icon.notify(message, title)
        except Exception:  # noqa: BLE001
            pass

    def _start_minimized(self) -> None:
        if self._tray_icon is not None:
            self._hide_to_tray()
        else:
            self.iconify()

    def _on_window_close(self) -> None:
        # 有托盘则隐藏到托盘后台常驻；否则直接退出。
        if self._tray_icon is not None:
            self._hide_to_tray()
        else:
            self._on_close()

    def _on_unmap(self, event=None) -> None:  # noqa: ANN001
        # 点击最小化按钮时隐藏到托盘（仅托盘可见）。withdraw 后 state 变为 withdrawn，
        # 不再满足 iconic 条件，避免递归。
        if event is not None and event.widget is not self:
            return
        if self._tray_icon is not None and self.state() == "iconic":
            self._hide_to_tray()

    def _hide_to_tray(self) -> None:
        self.withdraw()
        if not self._tray_notified:
            self._tray_notified = True
            self._notify(t("tray.minimized"))

    def _show_window(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        self._icons = self._load_icons()
        # —— 底部状态栏（先 pack，占住底部）——
        bar = tk.Frame(self, bg=_BAND, height=26)
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        self._statusbar_var = tk.StringVar(value=f"● {t('status.not_started')}")
        self._statusbar = tk.Label(
            bar, textvariable=self._statusbar_var, anchor="w",
            bg=_BAND, fg=_STATUS_COLORS["idle"], font=(_ui_font(), 9), padx=12, pady=3,
        )
        self._statusbar.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # —— 顶部工具栏：品牌图标 · 设置/蓝牙入口 · 右侧连接状态胶囊 ——
        # 应用名由系统标题栏承载，这里不再重复大标题，避免与窗口标题栏视觉冲突。
        toolbar = ttk.Frame(self, style="Toolbar.TFrame", padding=(12, 8, 12, 8))
        toolbar.pack(side=tk.TOP, fill=tk.X)
        self._header_icon = ttk.Label(toolbar, image=self._icons.get("headphones", ""),
                                      style="Toolbar.TLabel")
        self._header_icon.pack(side=tk.LEFT, padx=(2, 10))
        ttk.Separator(toolbar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10), pady=2)
        self._btn_settings = ttk.Button(
            toolbar, text=t("btn.settings"), image=self._icons.get("settings", ""), compound=tk.LEFT,
            style="Toolbar.TButton", command=self._open_settings,
        )
        self._btn_settings.pack(side=tk.LEFT)
        self._btn_bt_settings = ttk.Button(
            toolbar, text=t("btn.bluetooth_settings"), image=self._icons.get("bluetooth", ""),
            compound=tk.LEFT, style="Toolbar.TButton", command=self._open_bt_settings,
        )
        self._btn_bt_settings.pack(side=tk.LEFT, padx=(8, 0))
        # 连接状态胶囊放右侧：与底部状态栏互补（此处一眼可见，底部带设备名详情）。
        self._pill_var = tk.StringVar(value=t("status.not_started"))
        self._pill = tk.Label(
            toolbar, textvariable=self._pill_var, bg=_STATUS_COLORS["idle"], fg="#ffffff",
            font=(_ui_font(), 9, "bold"), padx=12, pady=3,
        )
        self._pill.pack(side=tk.RIGHT)
        ttk.Separator(self, orient=tk.HORIZONTAL).pack(side=tk.TOP, fill=tk.X)

        # —— 主体 ——
        body = ttk.Frame(self, padding=(14, 8, 14, 6))
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        self._hint_label = ttk.Label(
            body,
            text=t("app.hint"),
            style="Hint.TLabel", wraplength=640,
        )
        self._hint_label.pack(fill=tk.X, pady=(0, 8))

        # 设备列表（两列：设备 / 状态）
        self._list_frame = ttk.LabelFrame(body, text=t("device.list_title"), padding=2)
        list_frame = self._list_frame
        list_frame.pack(fill=tk.BOTH, expand=True)
        self._tree = ttk.Treeview(
            list_frame, columns=("status",), show="tree headings", height=7, selectmode="browse",
        )
        self._tree.heading("#0", text=t("device.column_name"), anchor="w")
        self._tree.heading("status", text=t("device.column_status"), anchor="w")
        self._tree.column("#0", anchor="w", stretch=True)
        self._tree.column("status", width=120, anchor="w", stretch=False)
        self._tree.tag_configure("connected", foreground=_STATUS_COLORS["connected"])
        self._tree.tag_configure("connecting", foreground=_STATUS_COLORS["connecting"])
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        sb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self._tree.yview)
        sb.pack(side=tk.LEFT, fill=tk.Y, pady=4)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.bind("<Double-1>", lambda _e: self._on_connect())

        # 主操作按钮行
        actions = ttk.Frame(body)
        actions.pack(fill=tk.X, pady=(8, 4))
        self._btn_connect = ttk.Button(actions, text=t("btn.connect"), style="Accent.TButton",
                                       command=self._on_connect)
        self._btn_connect.pack(side=tk.LEFT)
        self._btn_disconnect = ttk.Button(actions, text=t("btn.disconnect"), command=self._on_disconnect,
                                          state=tk.DISABLED)
        self._btn_disconnect.pack(side=tk.LEFT, padx=(8, 0))
        # 刷新设备列表：补回软件启动后才连上、未被监听器捕获的手机。
        self._btn_refresh = ttk.Button(actions, text=t("btn.refresh"), command=self._on_refresh)
        self._btn_refresh.pack(side=tk.RIGHT)

        # 日志（常驻显示）
        log_head = ttk.Frame(body)
        log_head.pack(fill=tk.X, pady=(6, 0))
        self._log_label = ttk.Label(log_head, text=t("panel.log"), style="Hint.TLabel")
        self._log_label.pack(side=tk.LEFT)
        self._btn_clear_log = ttk.Button(log_head, text=t("btn.clear_log"), command=self._clear_log, width=6)
        self._btn_clear_log.pack(side=tk.RIGHT)
        self._log = scrolledtext.ScrolledText(
            body, height=7, state=tk.DISABLED, wrap=tk.WORD, font=("Consolas", 9),
            relief="flat", borderwidth=1, background=_SURFACE,
        )
        self._log.pack(fill=tk.BOTH, expand=True, pady=(2, 4))

        # 独立设置窗口：构建一次后隐藏，由工具栏“设置”入口唤出。
        self._build_settings_window()
        self._apply_translations()

    def _build_settings_window(self) -> None:
        """独立设置窗口（Toplevel）：界面语言、连接选项、音量/静音、输出格式。

        构建一次后 withdraw 隐藏，引用常驻，使 _apply_translations / _refresh_audio_output
        无需判存即可更新其中控件；关闭按钮/窗口关闭都只是隐藏而非销毁。
        """
        win = tk.Toplevel(self)
        win.title(t("settings.title"))
        win.configure(bg=_BG)
        win.transient(self)
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", self._hide_settings)
        win.withdraw()
        self._settings_win = win
        try:
            win.iconbitmap(asset_path("app.ico"))
        except Exception:  # noqa: BLE001 - 图标缺失不影响功能
            pass

        outer = ttk.Frame(win, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        # —— 常规：界面语言 + 连接选项 ——
        self._sec_general = ttk.LabelFrame(outer, text=t("settings.section_general"), padding=12)
        self._sec_general.pack(fill=tk.X)
        lang_row = ttk.Frame(self._sec_general)
        lang_row.pack(fill=tk.X, pady=(0, 8))
        self._lang_caption = ttk.Label(lang_row, text=t("lang.label"), style="Hint.TLabel")
        self._lang_caption.pack(side=tk.LEFT)
        self._lang_var = tk.StringVar()
        self._lang_combo = ttk.Combobox(
            lang_row, textvariable=self._lang_var, state="readonly", width=16,
        )
        self._lang_combo.pack(side=tk.LEFT, padx=(8, 0))
        self._lang_combo.bind("<<ComboboxSelected>>", self._on_language_changed)
        self._refresh_lang_combo()

        self._auto_var = tk.BooleanVar(value=self._settings.auto_connect)
        self._cb_auto = ttk.Checkbutton(self._sec_general, text=t("opt.auto_connect"),
                        variable=self._auto_var, command=self._on_options_changed)
        self._cb_auto.pack(anchor="w", pady=1)
        self._reconnect_var = tk.BooleanVar(value=self._settings.auto_reconnect)
        self._cb_reconnect = ttk.Checkbutton(self._sec_general, text=t("opt.auto_reconnect"),
                        variable=self._reconnect_var, command=self._on_options_changed)
        self._cb_reconnect.pack(anchor="w", pady=1)
        self._remember_var = tk.BooleanVar(value=bool(self._settings.preferred_device_id))
        self._cb_remember = ttk.Checkbutton(self._sec_general, text=t("opt.remember_device"),
                        variable=self._remember_var, command=self._on_remember_changed)
        self._cb_remember.pack(anchor="w", pady=1)
        self._notify_var = tk.BooleanVar(value=self._settings.notify_on_connect)
        self._cb_notify = ttk.Checkbutton(self._sec_general, text=t("opt.notify_on_connect"),
                        variable=self._notify_var, command=self._on_options_changed)
        self._cb_notify.pack(anchor="w", pady=1)

        # —— 音频输出：音量/静音 + 当前格式（只读，作用于系统默认输出设备）——
        self._sec_audio = ttk.LabelFrame(outer, text=t("settings.section_audio"), padding=12)
        self._sec_audio.pack(fill=tk.X, pady=(10, 0))
        audio_row = ttk.Frame(self._sec_audio)
        audio_row.pack(fill=tk.X)
        self._vol_caption = ttk.Label(audio_row, text=t("audio.volume"), style="Hint.TLabel")
        self._vol_caption.pack(side=tk.LEFT)
        self._vol_var = tk.DoubleVar(value=0.0)
        self._vol_scale = ttk.Scale(
            audio_row, from_=0, to=100, orient=tk.HORIZONTAL, length=200,
            variable=self._vol_var, command=self._on_volume_changed,
        )
        self._vol_scale.pack(side=tk.LEFT, padx=(8, 6))
        self._vol_scale.bind("<ButtonPress-1>", lambda *_: setattr(self, "_vol_dragging", True))
        self._vol_scale.bind("<ButtonRelease-1>", lambda *_: setattr(self, "_vol_dragging", False))
        self._vol_pct = ttk.Label(audio_row, text="—", style="Hint.TLabel", width=5)
        self._vol_pct.pack(side=tk.LEFT)
        self._mute_var = tk.BooleanVar(value=False)
        self._cb_mute = ttk.Checkbutton(audio_row, text=t("audio.mute"), variable=self._mute_var,
                                        command=self._on_mute_changed)
        self._cb_mute.pack(side=tk.LEFT, padx=(12, 0))
        out_row = ttk.Frame(self._sec_audio)
        out_row.pack(fill=tk.X, pady=(8, 0))
        self._audio_out_caption = ttk.Label(out_row, text=t("audio.output"), style="Hint.TLabel")
        self._audio_out_caption.pack(side=tk.LEFT)
        self._audio_out_label = ttk.Label(out_row, text="—", style="Hint.TLabel")
        self._audio_out_label.pack(side=tk.LEFT, padx=(8, 0))

        # 关闭按钮
        self._btn_settings_close = ttk.Button(outer, text=t("btn.close"), command=self._hide_settings)
        self._btn_settings_close.pack(anchor="e", pady=(12, 0))

    def _open_settings(self) -> None:
        """唤出独立设置窗口，并居中到主窗口上方。"""
        win = self._settings_win
        win.deiconify()
        win.update_idletasks()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - win.winfo_width()) // 2)
        y = self.winfo_rooty() + 60
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        win.lift()
        win.focus_force()

    def _hide_settings(self) -> None:
        self._settings_win.withdraw()

    def _fit_to_content(self) -> None:
        """构建完成后把初始窗口高度收尾到内容所需高度（保持宽度），保证设备列表与
        常驻日志区完整显示。按实际请求高度计算，自适应不同 DPI/字体与中英文标签宽度。"""
        self.update_idletasks()
        cur_w = self.winfo_width()
        width = cur_w if cur_w > 1 else max(700, self.winfo_reqwidth())
        height = self.winfo_reqheight()
        self.minsize(600, height)
        self.geometry(f"{width}x{height}")

    # ------------------------------------------------------------- 音频输出
    def _on_volume_changed(self, _value=None) -> None:  # noqa: ANN001
        pct = int(round(self._vol_var.get()))
        self._vol_pct.config(text=f"{pct}%")
        # 用系统值回填滑块时不要再写回系统，避免无意义的来回设置。
        if not self._syncing_vol:
            self._audio.set_volume(pct / 100.0)

    def _on_mute_changed(self) -> None:
        self._audio.set_mute(self._mute_var.get())

    def _refresh_audio_output(self) -> None:
        """周期性读取默认输出设备状态，刷新音量滑块/静音/格式显示。"""
        try:
            info = self._audio.snapshot()
            self._last_output_info = info
            if info is not None and not self._vol_dragging:
                pct = int(round(info.volume * 100))
                self._syncing_vol = True
                try:
                    self._vol_var.set(pct)
                finally:
                    self._syncing_vol = False
                self._vol_pct.config(text=f"{pct}%")
                self._mute_var.set(info.mute)
            state = tk.NORMAL if info is not None else tk.DISABLED
            for w in (self._vol_scale, self._cb_mute):
                try:
                    w.config(state=state)
                except tk.TclError:
                    pass
            self._paint_audio_readout()
        finally:
            if not self._closing:
                self.after(_AUDIO_TICK_MS, self._refresh_audio_output)

    def _paint_audio_readout(self) -> None:
        if not self._audio.available():
            self._audio_out_label.config(text=t("audio.unavailable"))
            return
        info = self._last_output_info
        if info is None:
            self._audio_out_label.config(text="—")
            return
        if info.sample_rate:
            fmt = t("audio.format", rate=info.sample_rate, bits=info.bits,
                    channels=self._channel_text(info.channels))
            text = f"{info.name} · {fmt}" if info.name else fmt
        else:
            text = info.name or "—"
        self._audio_out_label.config(text=text)

    @staticmethod
    def _channel_text(n: int) -> str:
        if n == 1:
            return t("audio.ch_mono")
        if n == 2:
            return t("audio.ch_stereo")
        if n > 2:
            return t("audio.ch_multi", n=n)
        return "—"

    # ------------------------------------------------------------- 接收器

    def _refresh_lang_combo(self) -> None:
        """用本地化名称（简体中文 / English）填充语言下拉框，并选中当前语言。"""
        langs = available_languages()
        self._lang_code_by_name = {name: code for code, name in langs}
        self._lang_combo.config(values=[name for _, name in langs])
        current = get_language()
        self._lang_var.set(next((name for code, name in langs if code == current), current))

    def _on_language_changed(self, _event=None) -> None:  # noqa: ANN001
        code = self._lang_code_by_name.get(self._lang_var.get(), get_language())
        set_language(code)
        self._settings.language = get_language()
        config.save(self._settings)
        self._apply_translations()

    def _apply_translations(self) -> None:
        self.title(t("app.title"))
        self._init_styles()
        if hasattr(self, "_hint_label"):
            self._hint_label.config(text=t("app.hint"))
        if hasattr(self, "_list_frame"):
            self._list_frame.config(text=t("device.list_title"))
        if hasattr(self, "_tree"):
            self._tree.heading("#0", text=t("device.column_name"))
            self._tree.heading("status", text=t("device.column_status"))
        if hasattr(self, "_btn_connect"):
            self._btn_connect.config(text=t("btn.connect"))
        if hasattr(self, "_btn_disconnect"):
            self._btn_disconnect.config(text=t("btn.disconnect"))
        if hasattr(self, "_btn_refresh"):
            self._btn_refresh.config(text=t("btn.refresh"))
        if hasattr(self, "_btn_bt_settings"):
            self._btn_bt_settings.config(text=t("btn.bluetooth_settings"))
        if hasattr(self, "_btn_settings"):
            self._btn_settings.config(text=t("btn.settings"))
        if hasattr(self, "_settings_win"):
            self._settings_win.title(t("settings.title"))
        if hasattr(self, "_sec_general"):
            self._sec_general.config(text=t("settings.section_general"))
        if hasattr(self, "_sec_audio"):
            self._sec_audio.config(text=t("settings.section_audio"))
        if hasattr(self, "_btn_settings_close"):
            self._btn_settings_close.config(text=t("btn.close"))
        for attr, key in (
            ("_cb_auto", "opt.auto_connect"),
            ("_cb_reconnect", "opt.auto_reconnect"),
            ("_cb_remember", "opt.remember_device"),
            ("_cb_notify", "opt.notify_on_connect"),
        ):
            w = getattr(self, attr, None)
            if w is not None:
                w.config(text=t(key))
        if hasattr(self, "_log_label"):
            self._log_label.config(text=t("panel.log"))
        if hasattr(self, "_btn_clear_log"):
            self._btn_clear_log.config(text=t("btn.clear_log"))
        if hasattr(self, "_lang_combo"):
            self._refresh_lang_combo()
        if hasattr(self, "_lang_caption"):
            self._lang_caption.config(text=t("lang.label"))
        if hasattr(self, "_vol_caption"):
            self._vol_caption.config(text=t("audio.volume"))
        if hasattr(self, "_cb_mute"):
            self._cb_mute.config(text=t("audio.mute"))
        if hasattr(self, "_audio_out_caption"):
            self._audio_out_caption.config(text=t("audio.output"))
        if hasattr(self, "_audio_out_label"):
            self._paint_audio_readout()
        self._refresh_device_labels()
        self._paint_device_rows()
        if self._conn_state is ConnState.CONNECTED and self._connected_id:
            name = self._device_name(self._connected_id)
            self._set_status("connected", t("status.connected", name=name))
        elif self._conn_state is ConnState.CONNECTING:
            self._set_status("connecting", t("status.connecting"))
        elif self._conn_state is ConnState.FAILED:
            self._set_status("failed", t("status.failed"))
        elif self._conn_state is ConnState.DISCONNECTED:
            self._set_status("disconnected", t("status.disconnected"))
        elif self._receiver is None:
            self._set_status("failed", t("status.unsupported"))
        elif not self._tree.get_children():
            self._set_status("scan", t("status.no_devices"))
        else:
            self._set_status("scan", t("status.devices_found", count=len(self._tree.get_children())))

    def _start_receiver(self) -> None:
        self._receiver = BluetoothAudioReceiver(
            WinRTBackend(),
            self._events.put,
            connect_attempts=self._settings.connect_attempts,
            retry_backoff=self._settings.retry_backoff,
        )
        self._set_status("scan", t("status.scanning"))
        self._receiver.start()

    # --------------------------------------------------------- 设置持久化
    def _on_options_changed(self) -> None:
        self._settings.auto_connect = bool(self._auto_var.get())
        self._settings.auto_reconnect = bool(self._reconnect_var.get())
        self._settings.notify_on_connect = bool(self._notify_var.get())
        config.save(self._settings)
        # 重新开启自动连接时，给所有在场设备一次新机会。
        if self._settings.auto_connect:
            self._auto_suppressed.clear()
            self._auto_attempts.clear()
            self._auto_next.clear()

    def _on_remember_changed(self) -> None:
        if self._remember_var.get():
            target = self._connected_id or self._connecting_id or self._selected_device()
            if target:
                with_name = self._device_name(target)
                self._settings.preferred_device_id = target
                self._settings.preferred_device_name = with_name
                self._append_log(t("log.remembered", name=with_name))
            else:
                self._append_log(t("log.remember_need_device"))
                self._remember_var.set(False)
                return
        else:
            self._settings.preferred_device_id = ""
            self._settings.preferred_device_name = ""
        config.save(self._settings)
        self._refresh_device_labels()

    # ------------------------------------------------------------- 事件泵
    def _drain_events(self) -> None:
        try:
            while True:
                ev = self._events.get_nowait()
                self._dispatch(ev)
        except queue.Empty:
            pass
        self._drain_ui_cmds()
        self.after(80, self._drain_events)

    def _drain_ui_cmds(self) -> None:
        try:
            while True:
                cmd = self._ui_cmds.get_nowait()
                if cmd == "show":
                    self._show_window()
                elif cmd == "quit":
                    self._on_close()
        except queue.Empty:
            pass

    def _dispatch(self, ev: ReceiverEvent) -> None:
        if ev.kind is EventKind.DEVICES:
            self._refresh_devices(ev.devices)
        elif ev.kind is EventKind.LOG:
            self._append_log(ev.message)
        elif ev.kind is EventKind.ENUM_DONE:
            if not self._tree.get_children():
                self._set_status("scan", t("status.no_devices"))
        elif ev.kind is EventKind.SUPPORT:
            if not ev.ok:
                self._set_status("failed", t("status.unsupported"))
                self._append_log(t("log.support_warning", message=ev.message))
                self._btn_connect.config(state=tk.DISABLED)
        elif ev.kind is EventKind.CONN_STATE:
            self._on_conn_state(ev)

    def _refresh_devices(self, devices: tuple[DiscoveredDevice, ...]) -> None:
        selected = self._tree.selection()
        keep = selected[0] if selected else None
        existing = set(self._tree.get_children())
        wanted = {d.id for d in devices}
        for iid in existing - wanted:
            self._tree.delete(iid)
            # 设备离场：清空其自动连接簿记，下次重新出现时可再自动连。
            self._auto_attempts.pop(iid, None)
            self._auto_next.pop(iid, None)
            self._auto_suppressed.discard(iid)
        for d in devices:
            if d.id in existing:
                self._tree.item(d.id, text=d.name, image=self._device_icon(d.id))
            else:
                self._tree.insert("", tk.END, iid=d.id, text=d.name,
                                  image=self._device_icon(d.id), values=("",))
        if keep and keep in wanted:
            self._tree.selection_set(keep)
        if devices and self._pill_var.get() in (t("status.scanning"), t("status.no_devices")):
            self._set_status("scan", t("status.devices_found", count=len(devices)))
        self._paint_device_rows()
        self._auto_evaluate()

    def _device_icon(self, device_id: str):  # noqa: ANN201
        """首选设备用“手机+珊瑚星”图标，其余用普通手机图标；图标缺失则返回空（无图）。"""
        key = "device_pref" if device_id == self._settings.preferred_device_id else "device"
        return self._icons.get(key, "")

    def _device_name(self, device_id: str) -> str:
        if self._tree.exists(device_id):
            return self._tree.item(device_id, "text")
        if device_id == self._settings.preferred_device_id:
            return self._settings.preferred_device_name or device_id
        return device_id

    def _paint_device_rows(self) -> None:
        """根据当前连接状态，刷新每行的"状态"列与配色。"""
        for iid in self._tree.get_children():
            if iid == self._connected_id:
                self._tree.set(iid, "status", t("device.row_connected"))
                self._tree.item(iid, tags=("connected",))
            elif iid == self._connecting_id and self._conn_state is ConnState.CONNECTING:
                self._tree.set(iid, "status", t("device.row_connecting"))
                self._tree.item(iid, tags=("connecting",))
            else:
                self._tree.set(iid, "status", "")
                self._tree.item(iid, tags=())

    # --------------------------------------------------------- 自动连接
    def _auto_tick(self) -> None:
        """周期性重新评估自动连接（处理失败冷却后的重试）。"""
        self._auto_evaluate()
        self.after(_AUTO_TICK_MS, self._auto_tick)

    def _device_ids_in_order(self) -> list[str]:
        ids = list(self._tree.get_children())
        pref = self._settings.preferred_device_id
        if pref and pref in ids:
            ids.remove(pref)
            ids.insert(0, pref)  # 优先尝试记住的设备
        return ids

    def _auto_evaluate(self) -> None:
        # 手机点击本电脑后会停留在"正在连接中"，直到电脑这端接受。开启自动连接后，
        # 程序会带冷却地反复尝试，直到连上或达到上限——这是"每次都能播"的关键。
        if self._receiver is None or not self._auto_var.get():
            return
        if self._conn_state in (ConnState.CONNECTING, ConnState.CONNECTED):
            return
        now = time.monotonic()
        for device_id in self._device_ids_in_order():
            if device_id in self._auto_suppressed:
                continue
            if self._auto_attempts.get(device_id, 0) >= _AUTO_MAX_ATTEMPTS:
                continue
            if now < self._auto_next.get(device_id, 0.0):
                continue
            self._auto_attempts[device_id] = self._auto_attempts.get(device_id, 0) + 1
            # 预置冷却，避免在 FAILED 回来前重复触发；成功则会被清掉。
            self._auto_next[device_id] = now + _AUTO_COOLDOWN_S
            self._connecting_id = device_id
            self._tree.selection_set(device_id)
            attempt_no = self._auto_attempts[device_id]
            self._append_log(t("log.auto_connect_attempt", attempt=attempt_no,
                                name=self._device_name(device_id)))
            self._receiver.connect(device_id)
            break

    def _on_conn_state(self, ev: ReceiverEvent) -> None:
        state = ev.conn_state
        prev = self._conn_state
        self._conn_state = state
        dev_id = ev.device.id if ev.device else None
        if ev.message:
            self._append_log(ev.message)

        if state is ConnState.CONNECTING:
            self._connecting_id = dev_id
            self._connected_id = None
            self._set_status("connecting", t("status.connecting"))
            self._btn_connect.config(state=tk.DISABLED)
            self._btn_disconnect.config(state=tk.NORMAL)
        elif state is ConnState.CONNECTED:
            name = ev.device.name if ev.device else ""
            self._connected_id = dev_id
            self._set_status("connected", t("status.connected", name=name))
            self._btn_connect.config(state=tk.DISABLED)
            self._btn_disconnect.config(state=tk.NORMAL)
            if dev_id is not None:
                self._auto_attempts.pop(dev_id, None)   # 成功：清空尝试计数
                self._auto_next.pop(dev_id, None)
                self._auto_suppressed.discard(dev_id)
                if self._remember_var.get():
                    self._settings.preferred_device_id = dev_id
                    self._settings.preferred_device_name = name
                    config.save(self._settings)
                    self._refresh_device_labels()
            if self._notify_var.get():
                self._notify(t("notify.connected_body", name=name), title=t("notify.connected_title"))
        elif state in (ConnState.FAILED, ConnState.DISCONNECTED, ConnState.IDLE):
            label = t("status.failed") if state is ConnState.FAILED else t("status.disconnected")
            self._set_status("failed" if state is ConnState.FAILED else "disconnected", label)
            self._btn_connect.config(state=tk.NORMAL)
            self._btn_disconnect.config(state=tk.DISABLED)
            self._connected_id = None
            self._handle_connection_ended(state, prev, dev_id)
            self._connecting_id = None
        self._paint_device_rows()

    def _handle_connection_ended(
        self, state: ConnState, prev: ConnState | None, dev_id: str | None
    ) -> None:
        """连接结束（失败/断开）后的自动连接再决策。"""
        target = dev_id or self._connecting_id
        if target is None:
            return
        if self._user_disconnecting:
            # 用户主动断开：抑制自动重连，直到该设备重新出现或用户手动连接。
            self._user_disconnecting = False
            self._auto_suppressed.add(target)
            return
        if state is ConnState.FAILED:
            # 失败：设置冷却，由 _auto_tick 在冷却后重试（计数已在发起时累加）。
            self._auto_next[target] = time.monotonic() + _AUTO_COOLDOWN_S
            return
        # 意外断开（远端关闭/超出范围）：若开启自动重连，则清零计数立刻重连。
        if prev is ConnState.CONNECTED and self._reconnect_var.get():
            self._auto_attempts.pop(target, None)
            self._auto_next.pop(target, None)
            self._append_log(t("log.auto_reconnect_prepare", name=self._device_name(target)))

    def _refresh_device_labels(self) -> None:
        for d_id in self._tree.get_children():
            self._tree.item(d_id, text=self._device_name(d_id), image=self._device_icon(d_id))

    # -------------------------------------------------------------- 动作
    def _selected_device(self) -> str | None:
        sel = self._tree.selection()
        return sel[0] if sel else None

    def _on_connect(self) -> None:
        if self._receiver is None:
            return
        device_id = self._selected_device()
        if not device_id:
            self._append_log(t("log.select_device_first"))
            return
        # 手动连接：解除抑制、重置自动尝试簿记。
        self._auto_suppressed.discard(device_id)
        self._auto_attempts.pop(device_id, None)
        self._auto_next.pop(device_id, None)
        self._connecting_id = device_id
        self._receiver.connect(device_id)

    def _on_disconnect(self) -> None:
        if self._receiver is not None:
            self._user_disconnecting = True
            self._receiver.disconnect()

    def _on_refresh(self) -> None:
        """手动重扫设备列表：重新枚举后由 DEVICES 事件刷新列表，
        新出现的设备会在 _auto_evaluate 里获得一次自动连接机会。"""
        if self._receiver is None:
            return
        self._set_status("scan", t("status.scanning"))
        self._receiver.refresh()

    def _open_bt_settings(self) -> None:
        try:
            os.startfile("ms-settings:bluetooth")  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self._append_log(t("log.open_bt_settings_failed", error=exc))

    # -------------------------------------------------------------- 杂项
    def _set_status(self, key: str, text: str) -> None:
        color = _STATUS_COLORS.get(key, _STATUS_COLORS["idle"])
        # 顶部胶囊：短状态词（仅取破折号前部分，避免过长）。
        short = text.split(" · ")[0]
        self._pill_var.set(short)
        self._pill.config(bg=color)
        # 底部状态栏：完整详情 + 圆点。
        self._statusbar_var.set(f"● {text}")
        self._statusbar.config(fg=color)

    def _append_log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self._log.config(state=tk.NORMAL)
        self._log.insert(tk.END, f"[{stamp}] {message}\n")
        self._log.see(tk.END)
        self._log.config(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self._log.config(state=tk.NORMAL)
        self._log.delete("1.0", tk.END)
        self._log.config(state=tk.DISABLED)

    def _on_close(self) -> None:
        self._closing = True
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:  # noqa: BLE001
                pass
            self._tray_icon = None
        if self._receiver is not None:
            self._receiver.stop()
        self.destroy()


def main() -> None:
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
