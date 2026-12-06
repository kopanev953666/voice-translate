"""On-demand setup of the offline Whisper engine: pip-install faster-whisper and download one model.

Nothing here runs at import time; only ensure_ready() installs or downloads.
In the installed VoiceTranslate.exe there is no Python on disk: the exe runs its bundled pip
(`VoiceTranslate.exe --pip install --target <LIBS_DIR> ...`) and the libraries live in LIBS_DIR.
"""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from .errors import VTError

PACKAGE = "faster-whisper"
CREATE_NO_WINDOW = 0x08000000
INSTALL_TIMEOUT = 15 * 60  # seconds
LIBS_DIR_NAME = "pylibs"   # under %APPDATA%\\VoiceTranslate, used only by the installed .exe
REQUIRED_FILES = ("model.bin", "config.json", "tokenizer.json")
# approximate download sizes, MB — only for the "из ~N МБ" hint
APPROX_MB = {"base": 145, "small": 485, "medium": 1530}


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def libs_dir() -> Path:
    from .config import APP_DIR
    return APP_DIR / LIBS_DIR_NAME


def add_libs_to_path() -> None:
    """Installed .exe: let imports find faster-whisper downloaded into LIBS_DIR (after the bundled libraries)."""
    if not is_frozen():
        return
    d = str(libs_dir())
    if d not in sys.path:
        sys.path.append(d)
        importlib.invalidate_caches()


def is_installed() -> bool:
    add_libs_to_path()
    return importlib.util.find_spec("faster_whisper") is not None


def _console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    return str(exe)


def install(progress: Callable[[str], None]) -> None:
    progress("Устанавливаю распознавание на компьютере (faster-whisper)…")
    if is_frozen():
        target = libs_dir()
        target.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "--pip", "install", "--only-binary=:all:", "--disable-pip-version-check",
               "--no-warn-script-location", "--target", str(target), PACKAGE]
    else:
        cmd = [_console_python(), "-m", "pip", "install", PACKAGE]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=INSTALL_TIMEOUT,
                              creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        raise VTError("Установка распознавания на компьютере не уложилась в 15 минут — проверьте интернет "
                      "и попробуйте снова") from None
    except OSError:
        raise VTError("Не удалось запустить установку распознавания на компьютере") from None
    if proc.returncode != 0:
        raise VTError("Не удалось установить распознавание на компьютере — проверьте интернет и попробуйте снова")
    importlib.invalidate_caches()
    add_libs_to_path()
    progress("Распознавание на компьютере установлено")


def model_dir(model_size: str, models_dir: Path) -> Path:
    return Path(models_dir) / f"faster-whisper-{model_size}"


def model_ready(model_size: str, models_dir: Path) -> bool:
    d = model_dir(model_size, models_dir)
    try:
        if not all((d / f).is_file() for f in REQUIRED_FILES) or (d / "model.bin").stat().st_size <= 0:
            return False
        return any(p.is_file() for p in d.glob("vocabulary*.txt"))
    except OSError:
        return False


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _watch_size(path: Path, model_size: str, progress: Callable[[str], None],
                stop: threading.Event, interval: float) -> None:
    """Reports downloaded megabytes while snapshot_download fills `path` (incomplete files included)."""
    approx = APPROX_MB.get(model_size)
    last = -1
    while not stop.wait(interval):
        mb = _dir_size(path) // (1024 * 1024)
        if mb == last:
            continue
        last = mb
        if approx:
            pct = min(99, mb * 100 // approx)
            progress(f"Скачиваю модель Whisper «{model_size}»: {mb} МБ из ~{approx} МБ ({pct}%)")
        else:
            progress(f"Скачиваю модель Whisper «{model_size}»: {mb} МБ")


def download_model(model_size: str, models_dir: Path, progress: Callable[[str], None],
                   poll_interval: float = 1.5) -> None:
    progress(f"Скачиваю модель Whisper «{model_size}» — это может занять несколько минут…")
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise VTError("Распознавание на компьютере не установлено — выберите его в Настройках") from None
    target = model_dir(model_size, models_dir)
    target.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    watcher = threading.Thread(target=_watch_size, args=(target, model_size, progress, stop, poll_interval),
                               name="whisper-download-progress", daemon=True)
    watcher.start()
    try:
        snapshot_download(f"Systran/faster-whisper-{model_size}", local_dir=str(target))
    except Exception:
        raise VTError("Не удалось скачать модель Whisper — проверьте интернет и попробуйте снова") from None
    finally:
        stop.set()
        watcher.join(timeout=5)
    if not model_ready(model_size, models_dir):
        raise VTError("Модель Whisper скачалась не полностью — попробуйте снова")
    progress(f"Модель Whisper «{model_size}» готова")


def ensure_ready(model_size: str, models_dir: Path, progress: Callable[[str], None]) -> None:
    if not is_installed():
        install(progress)
    if not model_ready(model_size, models_dir):
        download_model(model_size, models_dir, progress)
