"""Speech/text -> translation -> inserter. No UI; called from a background thread."""

from __future__ import annotations

from dataclasses import dataclass

from .audio import is_silent
from .errors import EmptySpeechError
from .stt import SAMPLE_RATE, make_recognizer
from .translate import make_translator, translate_text

NO_TRANSLATION = "без перевода"


@dataclass
class Result:
    original: str
    translated: str
    translator_used: str


def insert_text(text: str, target: str = "claude") -> None:
    """Default inserter: delegates to voicetranslate.insert (imported lazily — it uses WinAPI)."""
    from .insert import insert_text as _insert_text
    _insert_text(text, target=target)


def process_text(text: str, s, translator=None, inserter=insert_text) -> Result:
    original = (text or "").strip()
    if not original:
        raise EmptySpeechError("Пустой текст")
    if s.source_lang == s.target_lang:
        translated, used = original, NO_TRANSLATION
    else:
        t = translator if translator is not None else make_translator(s)
        translated = translate_text(t, original, s.source_lang, s.target_lang)
        used = getattr(t, "last_used", "") or t.name
    inserter(translated, target=s.insert_target)
    return Result(original, translated, used)


def recognize_audio(pcm: bytes, s, recognizer=None) -> str:
    """Speech -> text in the source language, nothing translated or inserted (dictation into the input bar)."""
    if is_silent(pcm, sample_rate=SAMPLE_RATE):
        raise EmptySpeechError("Речь не распознана")
    r = recognizer if recognizer is not None else make_recognizer(s)
    text = r.recognize(pcm, s.source_lang)
    if not text or not text.strip():
        raise EmptySpeechError("Речь не распознана")
    return text.strip()


def process_audio(pcm: bytes, s, recognizer=None, translator=None, inserter=insert_text) -> Result:
    text = recognize_audio(pcm, s, recognizer=recognizer)
    return process_text(text, s, translator=translator, inserter=inserter)


def join_text(*parts: str) -> str:
    """Typed text + dictated text, one space between non-empty parts."""
    return " ".join(p.strip() for p in parts if p and p.strip())
