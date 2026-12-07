"""Settings stored as JSON in %APPDATA%\\VoiceTranslate\\config.json; API key encrypted with DPAPI."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_DIR: Path = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "VoiceTranslate"
MODELS_DIR: Path = APP_DIR / "models"
CONFIG_PATH: Path = APP_DIR / "config.json"

# code -> Russian display name. Add a language with one line.
LANGUAGES: dict[str, str] = {
    "ru": "Русский",
    "en": "Английский",
    "uk": "Украинский",
    "de": "Немецкий",
    "fr": "Французский",
    "es": "Испанский",
    "it": "Итальянский",
    "pt": "Португальский",
    "pl": "Польский",
    "tr": "Турецкий",
    "zh": "Китайский",
    "ja": "Японский",
    "ko": "Корейский",
    "kk": "Казахский",
    "be": "Белорусский",
}

_KEY_FIELD = "yandex_api_key"
_KEY_ENC_FIELD = "yandex_api_key_enc"


@dataclass
class Settings:
    source_lang: str = "ru"
    target_lang: str = "en"
    stt_engine: str = "google"        # "yandex" | "whisper" | "google"
    whisper_model: str = "small"      # "base" | "small" | "medium"
    translator: str = "auto"          # "auto" | "yandex" | "free"
    # plain in memory; on disk only as "yandex_api_key_enc"; hidden from repr/str
    yandex_api_key: str = field(default="", repr=False)
    yandex_folder_id: str = ""
    insert_target: str = "claude"     # "claude" | "active"
    hotkey_record: str = "ctrl+alt+space"
    hotkey_text: str = "ctrl+alt+t"
    max_record_seconds: int = 120
    autostart: bool = False
    float_button: bool = True         # round always-on-top button that starts/stops recording
    float_x: int = -1                 # its saved screen position; -1 = default (right edge, centred)
    float_y: int = -1
    # back-translation of Claude replies (no Claude tokens)
    hotkey_reply: str = "ctrl+alt+r"  # translate the text the user copied
    hotkey_last_reply: str = ""       # translate Claude's reply (= the bar's RU button); "" = no key
    hotkey_speak: str = ""            # read the translation aloud / stop
    hotkey_bar: str = ""              # show / hide the input bar
    reply_auto: bool = False          # translate every finished Claude turn automatically
    reply_speak_auto: bool = False    # read the translation aloud right away
    tts_engine: str = "neural"        # "neural" (Microsoft neural voices, internet) | "windows" (SAPI, offline)
    tts_voice: str = "female"         # "female" | "male" (neural voice)
    tts_rate: int = 0                 # percent faster than normal (neural voice)
    reply_count: int = 0              # how many last Claude replies the bar button translates (1..3); 0 — auto
    installed_version: str = ""       # version of the installed .exe that last ran (see after_install)
    update_check: bool = True         # look for a newer version on GitHub once at start
    update_skip: str = ""             # a version the user chose to skip («Пропустить эту версию»)


def after_install(s: Settings, version: str) -> Settings | None:
    """First run of a newly installed version: the input bar is shown again (the user may have hidden it
    in an older version). Returns the changed settings, or None when nothing changed."""
    if s.installed_version == version:
        return None
    from dataclasses import replace
    changes = {"float_button": True, "installed_version": version}
    # 1.0.27: the RU button translates one reply by default (was two); a saved 2 from before is that old
    # default, so it becomes 1 once — a choice made later is kept
    if _version_tuple(s.installed_version) < (1, 0, 27) and s.reply_count == 2:
        changes["reply_count"] = 1
    # 1.0.32: automatic count is the new default; a saved 1 is the old default and becomes auto once
    if _version_tuple(s.installed_version) < (1, 0, 32) and changes.get("reply_count", s.reply_count) == 1:
        changes["reply_count"] = 0
    return replace(s, **changes)


def _version_tuple(text: str) -> tuple[int, ...]:
    import re
    m = re.match(r"(\d+(?:\.\d+)*)", text or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def load_settings(path: Path | None = None) -> Settings:
    path = Path(path) if path is not None else CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(data, dict):
        return Settings()

    defaults = Settings()
    values = {}
    for f in fields(Settings):
        if f.name == _KEY_FIELD:
            continue
        if f.name not in data:
            continue
        value = data[f.name]
        expected = type(getattr(defaults, f.name))
        # bool is a subclass of int: keep types strict in both directions
        if expected is int and isinstance(value, int) and not isinstance(value, bool):
            values[f.name] = value
        elif expected is not int and isinstance(value, expected):
            values[f.name] = value
    enc = data.get(_KEY_ENC_FIELD)
    values[_KEY_FIELD] = unprotect(enc) if isinstance(enc, str) else ""
    return Settings(**values)


def save_settings(s: Settings, path: Path | None = None) -> None:
    path = Path(path) if path is not None else CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(s)
    key = data.pop(_KEY_FIELD, "")
    data[_KEY_ENC_FIELD] = protect(key)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# --- DPAPI (CryptProtectData / CryptUnprotectData) via ctypes ---

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _blob_from(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise OSError("DPAPI is available only on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in, _buf = _blob_from(data)
    blob_out = _DataBlob()
    func = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    ok = func(ctypes.byref(blob_in), None, None, None, None,
              _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError("DPAPI call failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect(plain: str) -> str:
    if not plain:
        return ""
    return base64.b64encode(_dpapi(plain.encode("utf-8"), encrypt=True)).decode("ascii")


def unprotect(blob: str) -> str:
    if not blob:
        return ""
    try:
        raw = base64.b64decode(blob, validate=True)
        return _dpapi(raw, encrypt=False).decode("utf-8")
    except Exception:
        return ""
