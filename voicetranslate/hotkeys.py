"""Hotkeys of the program's actions: which actions exist, their settings fields, checks of a combination,
and turning a key pressed in a Tk window into a combination the `keyboard` library understands.
No windows here (tested without a screen).

A combination is written like keyboard expects it: "ctrl+alt+space", "f8", "ctrl+shift+num 5"; "" = no key.
Keys are recognised by their Windows virtual-key code, so the keyboard layout (Russian / English) does not matter.
"""

from __future__ import annotations

# action -> (settings field, label in Settings)
ACTIONS: dict[str, tuple[str, str]] = {
    "record": ("hotkey_record", "Запись: начать / закончить"),
    "text": ("hotkey_text", "Окно ввода текста"),
    "reply": ("hotkey_reply", "Перевести скопированный текст"),
    "last_reply": ("hotkey_last_reply", "Перевести ответ Claude (как кнопка RU)"),
    "speak": ("hotkey_speak", "Читать перевод вслух / остановить"),
    "bar": ("hotkey_bar", "Показать / скрыть строку ввода"),
}

MODIFIERS = ("ctrl", "alt", "shift", "windows")
_MOD_VK = {0x10: "shift", 0xA0: "shift", 0xA1: "shift", 0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
           0x12: "alt", 0xA4: "alt", 0xA5: "alt", 0x5B: "windows", 0x5C: "windows"}
VK_ESCAPE = 0x1B

_VK_NAMES: dict[int, str] = {
    0x20: "space", 0x0D: "enter", 0x09: "tab", 0x08: "backspace", 0x2D: "insert", 0x2E: "delete",
    0x24: "home", 0x23: "end", 0x21: "page up", 0x22: "page down",
    0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
    0x13: "pause", 0x91: "scroll lock", 0x2C: "print screen",
    0xAD: "volume mute", 0xAE: "volume down", 0xAF: "volume up",
    0xB0: "next track", 0xB1: "previous track", 0xB2: "stop media", 0xB3: "play/pause media",
}
_VK_NAMES.update({0x41 + i: chr(ord("a") + i) for i in range(26)})
_VK_NAMES.update({0x30 + i: str(i) for i in range(10)})
_VK_NAMES.update({0x60 + i: f"num {i}" for i in range(10)})
_VK_NAMES.update({0x70 + i: f"f{i + 1}" for i in range(24)})

# keys that may not be a hotkey on their own: they are typed all the time
_TYPING_KEYS = {"space", "enter", "tab", "backspace", "delete", "home", "end", "page up", "page down",
                "left", "up", "right", "down", "insert"}

_PRETTY = {"space": "Пробел", "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "windows": "Win", "win": "Win",
           "enter": "Enter", "page up": "PgUp", "page down": "PgDn", "print screen": "PrtSc",
           "play/pause media": "Play/Pause", "volume up": "Громкость +", "volume down": "Громкость −",
           "volume mute": "Без звука"}


def normalize_hotkey(combo: str) -> str:
    return "+".join(p.strip() for p in (combo or "").lower().split("+") if p.strip())


def pretty_hotkey(combo: str) -> str:
    """ctrl+alt+space -> Ctrl+Alt+Пробел; "" -> «нет»."""
    combo = normalize_hotkey(combo)
    if not combo:
        return "нет"
    return "+".join(_PRETTY.get(p, p.upper() if len(p) <= 3 else p.capitalize()) for p in combo.split("+"))


def is_modifier_vk(vk: int) -> bool:
    return vk in _MOD_VK


def modifier_of(vk: int) -> str | None:
    return _MOD_VK.get(vk)


def key_name(vk: int) -> str | None:
    """The keyboard-library name of a non-modifier key by its virtual-key code; None = cannot be assigned."""
    return _VK_NAMES.get(vk)


def combo_from_keys(mods: set[str], vk: int) -> str | None:
    """A pressed key with the modifiers held -> "ctrl+alt+t"; None when the key cannot be assigned."""
    name = key_name(vk)
    if name is None:
        return None
    return "+".join([m for m in MODIFIERS if m in mods] + [name])


def hotkey_problem(combo: str) -> str | None:
    """Why this combination cannot be a hotkey (Russian, for the user), or None when it can."""
    parts = normalize_hotkey(combo).split("+")
    if not parts or parts == [""]:
        return None
    main = [p for p in parts if p not in MODIFIERS]
    if not main:
        return "Нужна обычная клавиша, не только Ctrl, Alt, Shift или Win"
    mods = [p for p in parts if p in MODIFIERS]
    key = main[-1]
    typed = len(key) == 1 or key in _TYPING_KEYS or key.startswith("num ")
    if (not mods or mods == ["shift"]) and typed:
        return f"«{pretty_hotkey(combo)}» мешала бы печатать — добавьте Ctrl или Alt, или возьмите F1–F24"
    return None


def hotkey_conflict(combos: dict[str, str]) -> str | None:
    """Two actions on the same keys: the message, or None."""
    seen: dict[str, str] = {}
    for action, combo in combos.items():
        combo = normalize_hotkey(combo)
        if not combo:
            continue
        if combo in seen:
            a, b = ACTIONS.get(seen[combo], ("", seen[combo]))[1], ACTIONS.get(action, ("", action))[1]
            return f"«{pretty_hotkey(combo)}» уже назначена: «{a}» и «{b}»"
        seen[combo] = action
    return None


def hotkey_map(settings) -> dict[str, str]:
    """{action: combination} from the settings."""
    return {a: normalize_hotkey(getattr(settings, f, "")) for a, (f, _label) in ACTIONS.items()}
