"""Windows shortcuts (.lnk) via PowerShell + WScript.Shell: desktop shortcut and autostart."""

from __future__ import annotations

import base64
import ctypes
import subprocess
import sys
from pathlib import Path

from .errors import VTError

PROJECT_DIR: Path = Path(__file__).resolve().parent.parent
LNK_NAME = "Voice Translate.lnk"
CREATE_NO_WINDOW = 0x08000000
CSIDL_DESKTOPDIRECTORY = 0x0010
CSIDL_STARTUP = 0x0007


def pythonw_path(project_dir: Path = PROJECT_DIR) -> Path:
    return Path(project_dir) / ".venv" / "Scripts" / "pythonw.exe"


def is_frozen() -> bool:
    """True inside the installed VoiceTranslate.exe (PyInstaller build)."""
    return bool(getattr(sys, "frozen", False))


def launch_command(project_dir: Path = PROJECT_DIR) -> tuple[Path, str, Path]:
    """(target, arguments, working folder) that starts the program."""
    if is_frozen():
        exe = Path(sys.executable)
        return exe, "", exe.parent
    return pythonw_path(project_dir), "-m voicetranslate", Path(project_dir)


def _special_folder(csidl: int) -> Path:
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) != 0:
        raise VTError("Не удалось найти системную папку Windows")
    return Path(buf.value)


def desktop_dir() -> Path:
    return _special_folder(CSIDL_DESKTOPDIRECTORY)


def startup_dir() -> Path:
    return _special_folder(CSIDL_STARTUP)


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def create_shortcut(lnk: Path, project_dir: Path = PROJECT_DIR, icon: Path | None = None,
                    runner=subprocess.run) -> None:
    target, arguments, workdir = launch_command(project_dir)
    if icon is None and is_frozen():
        icon = target
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$ws = New-Object -ComObject WScript.Shell",
        f"$s = $ws.CreateShortcut({_ps_quote(lnk)})",
        f"$s.TargetPath = {_ps_quote(target)}",
        f"$s.Arguments = {_ps_quote(arguments)}",
        f"$s.WorkingDirectory = {_ps_quote(workdir)}",
        "$s.Description = 'Voice Translate'",
    ]
    if icon is not None:
        lines.append(f"$s.IconLocation = {_ps_quote(str(icon) + ',0')}")
    lines.append("$s.Save()")
    encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-EncodedCommand", encoded]
    try:
        proc = runner(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
    except OSError:
        raise VTError("Не удалось создать ярлык: PowerShell недоступен") from None
    if proc.returncode != 0:
        raise VTError(f"Не удалось создать ярлык {Path(lnk).name}")


def is_autostart_enabled(folder: Path | None = None) -> bool:
    return ((folder or startup_dir()) / LNK_NAME).exists()


def set_autostart(enabled: bool, folder: Path | None = None, icon: Path | None = None,
                  runner=subprocess.run) -> None:
    lnk = (folder or startup_dir()) / LNK_NAME
    if enabled:
        create_shortcut(lnk, icon=icon, runner=runner)
    else:
        try:
            lnk.unlink(missing_ok=True)
        except OSError:
            raise VTError("Не удалось убрать программу из автозагрузки") from None
