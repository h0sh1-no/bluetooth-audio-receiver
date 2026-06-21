"""轻量 i18n：JSON 词典 + ``t()`` 翻译函数，无第三方依赖。

语言选择优先级：已调用 ``set_language`` > 配置中的 ``language`` > 系统区域 >
默认 ``zh-CN``。支持运行时切换并持久化到 config.json。
"""

from __future__ import annotations

import json
import locale
import os
import sys
from pathlib import Path
from typing import Any

SUPPORTED_LOCALES = ("zh-CN", "en")
DEFAULT_LOCALE = "zh-CN"

_current_locale = DEFAULT_LOCALE
_catalog: dict[str, str] = {}


def _locale_dir() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller 把语言文件打到 _MEIPASS/bt_audio_receiver/locales
        # （见 build_exe.ps1 / .spec 的 add-data 目标路径），优先用它；
        # 若改用扁平 add-data 目标，则回退到 _MEIPASS/locales。
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
        packaged = base / "bt_audio_receiver" / "locales"
        return packaged if packaged.is_dir() else base / "locales"
    return Path(__file__).resolve().parent / "locales"


def _detect_system_locale() -> str:
    for getter in (locale.getlocale, locale.getdefaultlocale):
        try:
            loc, _ = getter()
            if loc:
                normalized = loc.replace("_", "-")
                if normalized.startswith("zh"):
                    return "zh-CN"
                if normalized.startswith("en"):
                    return "en"
        except Exception:  # noqa: BLE001
            pass
    return DEFAULT_LOCALE


def normalize_locale(value: str | None) -> str:
    if not value:
        return DEFAULT_LOCALE
    raw = str(value).strip().replace("_", "-")
    if raw.lower() in ("zh", "zh-cn", "zh-hans", "chinese"):
        return "zh-CN"
    if raw.lower().startswith("en"):
        return "en"
    if raw in SUPPORTED_LOCALES:
        return raw
    return DEFAULT_LOCALE


def _load_catalog(locale_name: str) -> dict[str, str]:
    path = _locale_dir() / f"{locale_name}.json"
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if locale_name != DEFAULT_LOCALE:
            return _load_catalog(DEFAULT_LOCALE)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def set_language(locale_name: str) -> str:
    """切换当前语言并返回规范化后的 locale。"""
    global _current_locale, _catalog
    normalized = normalize_locale(locale_name)
    _current_locale = normalized
    _catalog = _load_catalog(normalized)
    return normalized


def get_language() -> str:
    return _current_locale


def available_languages() -> tuple[tuple[str, str], ...]:
    return (
        ("zh-CN", _load_catalog("zh-CN").get("lang.zh_cn", "简体中文")),
        ("en", _load_catalog("en").get("lang.en", "English")),
    )


def t(key: str, /, **kwargs: Any) -> str:
    """按 key 取译文；缺失时回退到 zh-CN，再回退到 key 本身。"""
    text = _catalog.get(key)
    if text is None and _current_locale != DEFAULT_LOCALE:
        text = _load_catalog(DEFAULT_LOCALE).get(key)
    if text is None:
        text = key
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text


def init_from_settings(language: str | None = None) -> str:
    env = os.environ.get("BT_AUDIO_LANG")
    chosen = env or language or _detect_system_locale()
    return set_language(chosen)