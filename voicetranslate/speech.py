"""Read text aloud.

Voices:
- "neural" (default): Microsoft's natural neural voices, the ones Edge's «Read aloud» uses (edge-tts, free,
  needs the internet; the text is sent to Microsoft). The text is cut into pieces: the first piece is short so
  the voice starts in about a second, the next ones are made while the previous one plays.
  Microsoft's service sometimes accepts the request and sends no sound for a long time (seen 8 of 10 requests
  on 05.12.2026). So its first sound is awaited MS_FIRST_AUDIO seconds only; then the Google Translate voice
  reads instead (good quality, fast), and Microsoft is not asked again for MS_PAUSE seconds.
- "windows": the voice installed in Windows (SAPI 5). Works offline, sounds less natural. Also the last resort
  when no online voice answers.

speak() never blocks and never raises: problems are reported through `notify(text)`.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import tempfile
import threading
import time
from typing import Callable

from .errors import VTError

log = logging.getLogger(__name__)

ENGINES = ("neural", "windows")
GENDERS = ("female", "male")
RATES = (-20, 0, 20, 40)            # percent faster than normal, for the neural voice

# neural voice per language: (female, male)
NEURAL = {
    "ru": ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"),
    "en": ("en-US-AriaNeural", "en-US-GuyNeural"),
    "de": ("de-DE-KatjaNeural", "de-DE-ConradNeural"),
    "fr": ("fr-FR-DeniseNeural", "fr-FR-HenriNeural"),
    "es": ("es-ES-ElviraNeural", "es-ES-AlvaroNeural"),
    "it": ("it-IT-ElsaNeural", "it-IT-DiegoNeural"),
    "uk": ("uk-UA-PolinaNeural", "uk-UA-OstapNeural"),
    "pl": ("pl-PL-ZofiaNeural", "pl-PL-MarekNeural"),
    "pt": ("pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"),
    "zh": ("zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural"),
    "ja": ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural"),
    "ko": ("ko-KR-SunHiNeural", "ko-KR-InJoonNeural"),
    "tr": ("tr-TR-EmelNeural", "tr-TR-AhmetNeural"),
}
FIRST_PIECE = 220        # characters: short, so the voice starts quickly
PIECE = 900
NEURAL_TIMEOUT = 30      # seconds for one whole piece once its sound started
MS_FIRST_AUDIO = 6       # seconds to wait for Microsoft's first sound, then the Google voice is used
MS_PAUSE = 600           # after Microsoft did not answer, use the Google voice this many seconds
GOOGLE_LIMIT = 190       # characters per Google Translate voice request (its limit is about 200)
GOOGLE_TTS = "https://translate.google.com/translate_tts"

MSG_OFFLINE = "Нет связи с голосовыми сервисами Microsoft и Google — читаю голосом Windows"
MSG_GOOGLE = "Голос Microsoft не отвечает — читаю голосом Google"
TITLE_MS_FAILED = "Голос Microsoft не сработал"
TITLE_ONLINE_FAILED = "Онлайн-голоса не сработали"


def voice_failure_reason(e: BaseException) -> str:
    """Why an online voice did not work, in plain words for the user."""
    import re
    name = type(e).__name__
    text = str(e)
    if isinstance(e, TimeoutError) or "no audio" in text.lower() or name == "NoAudioReceived":
        return f"сервис не прислал звук за {MS_FIRST_AUDIO} секунд"
    status = getattr(e, "status", None)
    if not isinstance(status, int):
        m = re.search(r"HTTP (\d{3})", text)
        status = int(m.group(1)) if m else None
    if isinstance(status, int):
        if status in (401, 403):
            return f"сервис отклонил запрос (код {status}) — обычно так бывает, когда сервис меняет правила доступа"
        if status == 429:
            return "сервис ограничил число запросов (код 429) — повторите позже"
        return f"сервис ответил ошибкой (код {status})"
    if isinstance(e, (ConnectionError, OSError)) or name in (
            "ClientConnectorError", "ClientConnectionError", "ServerDisconnectedError", "WebSocketError",
            "ConnectionClosedBeforeAudio", "ClientOSError"):
        return "нет связи с сервисом — проверьте интернет, VPN или прокси"
    return f"непредвиденная ошибка ({name})"


class OnlineVoiceError(Exception):
    """Neither Microsoft nor Google read the text; the reasons for both."""

    def __init__(self, ms_reason: str, google_reason: str):
        super().__init__(f"Microsoft: {ms_reason}; Google: {google_reason}")
        self.ms_reason, self.google_reason = ms_reason, google_reason

# SAPI wants the Windows language id (LCID, hex) of the voice
LCID = {"ru": "419", "en": "409", "de": "407", "fr": "40C", "es": "C0A", "it": "410", "uk": "422",
        "pl": "415", "pt": "816", "zh": "804", "ja": "411", "ko": "412", "tr": "41F"}
SVSF_ASYNC, SVSF_PURGE = 1, 2
SRSE_IS_SPEAKING = 2

SENTENCE_END = re.compile(r"(?<=[.!?…:;])\s+|\n+")


def no_voice_message(lang: str) -> str:
    return (f"В Windows нет голоса для языка «{lang}» — добавьте его: Параметры → Время и язык → "
            "Речь → Добавить голоса")


def neural_voice(lang: str, gender: str = "female") -> str | None:
    pair = NEURAL.get(lang)
    if not pair:
        return None
    return pair[1] if gender == "male" else pair[0]


def rate_text(rate: int) -> str:
    return f"{'+' if rate >= 0 else ''}{int(rate)}%"


def split_for_speech(text: str, first: int = FIRST_PIECE, limit: int = PIECE) -> list[str]:
    """Pieces at sentence ends: the first one at most `first` characters, the others at most `limit`.
    A sentence longer than the limit is cut at spaces."""
    sentences = []
    for s in SENTENCE_END.split(text):
        s = s.strip()
        if not s:
            continue
        while len(s) > limit:
            cut = s.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            sentences.append(s[:cut].strip())
            s = s[cut:].strip()
        if s:
            sentences.append(s)
    pieces: list[str] = []
    cur = ""
    for s in sentences:
        cap = first if not pieces else limit
        if cur and len(cur) + 1 + len(s) > cap:
            pieces.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}" if cur else s
    if cur:
        pieces.append(cur)
    return pieces


# ---------------------------------------------------------------- Windows voice (SAPI 5), Tk thread only

class WindowsVoice:
    def __init__(self):
        self._voice = None
        self._lang = ""

    def _voice_for(self, lang: str):
        if self._voice is not None and self._lang == lang:
            return self._voice
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()      # the Tk thread may not have COM yet (comtypes first loaded elsewhere)
        except OSError:
            pass
        try:
            voice = comtypes.client.CreateObject("SAPI.SpVoice")
        except Exception:
            log.exception("SAPI not available")
            raise VTError("Озвучивание недоступно в этой Windows") from None
        lcid = LCID.get(lang)
        voices = voice.GetVoices(f"Language={lcid}", "") if lcid else None
        if voices is None or voices.Count == 0:
            raise VTError(no_voice_message(lang))
        voice.Voice = voices.Item(0)
        self._voice, self._lang = voice, lang
        return voice

    def speak(self, text: str, lang: str) -> None:
        self._voice_for(lang).Speak(text, SVSF_ASYNC | SVSF_PURGE)

    def stop(self) -> None:
        if self._voice is not None:
            try:
                self._voice.Speak("", SVSF_ASYNC | SVSF_PURGE)
            except Exception:
                pass

    def speaking(self) -> bool:
        if self._voice is None:
            return False
        try:
            return self._voice.Status.RunningState == SRSE_IS_SPEAKING
        except Exception:
            return False

    def has_voice(self, lang: str) -> bool:
        try:
            self._voice_for(lang)
            return True
        except VTError:
            return False


# ---------------------------------------------------------------- neural voice (edge-tts + MCI playback)

def synthesize(text: str, voice: str, rate: int, path: str) -> None:
    """One piece to an mp3 file. Raises on network errors."""
    import asyncio
    import edge_tts

    async def run():
        com = edge_tts.Communicate(text, voice, rate=rate_text(rate))
        stream = com.stream().__aiter__()
        with open(path, "wb") as f:
            started = time.monotonic()
            got = False
            while True:
                wait = MS_FIRST_AUDIO if not got else max(1.0, NEURAL_TIMEOUT - (time.monotonic() - started))
                try:
                    chunk = await asyncio.wait_for(stream.__anext__(), wait)
                except StopAsyncIteration:
                    break
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                    got = True
        if not got:
            raise RuntimeError("no audio")

    asyncio.run(run())


def google_pieces(text: str, limit: int = GOOGLE_LIMIT) -> list[str]:
    """Google's voice takes about 200 characters per request: cut at sentence ends, then at spaces."""
    return split_for_speech(text, first=limit, limit=limit)


def synthesize_google(text: str, lang: str, path: str) -> None:
    """The Google Translate voice to an mp3 file (several requests joined: mp3 frames simply follow)."""
    import requests
    with open(path, "wb") as f:
        for piece in google_pieces(text):
            r = requests.get(GOOGLE_TTS, params={"ie": "UTF-8", "q": piece, "tl": lang, "client": "tw-ob"},
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            if r.status_code != 200 or not r.headers.get("content-type", "").startswith("audio"):
                raise RuntimeError(f"Google voice: HTTP {r.status_code}")
            f.write(r.content)


class OnlineVoice:
    """Microsoft first; when it does not answer — Google, and Microsoft rests for MS_PAUSE seconds.
    `on_switch(reason)` is called (from a worker thread) when Google reads instead of Microsoft: `reason` says why
    Microsoft just failed, or is "" while Microsoft is resting after an earlier failure.
    When Google fails too, OnlineVoiceError carries both reasons."""

    def __init__(self, ms=None, google=None, clock=time.monotonic):
        self.ms = ms or synthesize
        self.google = google or synthesize_google
        self.clock = clock
        self.ms_down_until = 0.0
        self.ms_reason = ""
        self.on_switch: Callable[[str], None] = lambda reason: None

    def __call__(self, text: str, voice: str, rate: int, path: str) -> None:
        lang = voice.split("-")[0]
        fresh = ""
        if self.clock() >= self.ms_down_until:
            try:
                self.ms(text, voice, rate, path)
                return
            except Exception as e:
                log.warning("Microsoft voice did not answer (%s: %s), switching to Google", type(e).__name__, e)
                self.ms_down_until = self.clock() + MS_PAUSE
                self.ms_reason = fresh = voice_failure_reason(e)
        self.on_switch(fresh)
        try:
            self.google(text, lang, path)
        except Exception as e:
            log.warning("Google voice failed too (%s: %s)", type(e).__name__, e)
            raise OnlineVoiceError(self.ms_reason or "не отвечал", voice_failure_reason(e)) from e


class _Mci:
    """Plays mp3 files with the Windows MCI player (winmm, no extra libraries). One thread only."""

    def __init__(self):
        import ctypes
        self._send = ctypes.windll.winmm.mciSendStringW
        self._buf = ctypes.create_unicode_buffer(64)
        self._n = 0

    def _cmd(self, s: str) -> str:
        err = self._send(s, self._buf, 64, None)
        if err:
            raise OSError(f"MCI error {err}: {s.split(' ')[0]}")
        return self._buf.value

    def play(self, path: str, stop: threading.Event) -> None:
        self._n += 1
        alias = f"vt{self._n}"
        self._cmd(f'open "{path}" type mpegvideo alias {alias}')
        try:
            self._cmd(f"play {alias}")
            while not stop.is_set():
                if self._cmd(f"status {alias} mode") != "playing":
                    break
                time.sleep(0.05)
        finally:
            try:
                self._cmd(f"close {alias}")
            except OSError:
                pass


class _NeuralRun:
    """One speak() call: a maker thread writes pieces to mp3 files, a player thread plays them in order."""

    def __init__(self, pieces, voice, rate, on_fail, synth=synthesize, player_factory=_Mci):
        self.pieces, self.voice, self.rate = pieces, voice, rate
        self.on_fail, self.synth, self.player_factory = on_fail, synth, player_factory
        self.stop_event = threading.Event()
        self.done = threading.Event()
        self.user_stopped = False
        self.fallback_pending = False
        self.error: BaseException | None = None     # why the online voice failed (for the message to the user)
        self.files: queue.Queue = queue.Queue(maxsize=2)
        self.dir = tempfile.mkdtemp(prefix="vt-tts-")

    def start(self) -> None:
        threading.Thread(target=self._make, daemon=True, name="tts-make").start()
        threading.Thread(target=self._play, daemon=True, name="tts-play").start()

    def stop(self) -> None:
        self.stop_event.set()

    def _put(self, item) -> bool:
        while not self.stop_event.is_set():
            try:
                self.files.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _make(self) -> None:
        for i, piece in enumerate(self.pieces):
            if self.stop_event.is_set():
                break
            path = os.path.join(self.dir, f"{i}.mp3")
            try:
                self.synth(piece, self.voice, self.rate, path)
            except Exception as e:
                log.warning("neural voice failed on piece %d: %s", i, e)
                self.error = e
                self._put(("fail", i))
                return
            if not self._put(("file", path)):
                break
        self._put(("end", None))

    def _play(self) -> None:
        try:
            player = self.player_factory()
            while not self.stop_event.is_set():
                try:
                    kind, val = self.files.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "end":
                    break
                if kind == "fail":
                    if not self.stop_event.is_set():
                        self.fallback_pending = True
                        self.on_fail(" ".join(self.pieces[val:]))
                    break
                try:
                    player.play(val, self.stop_event)
                finally:
                    _remove(val)
        except Exception:
            log.exception("playback failed")
            if not self.stop_event.is_set():
                self.fallback_pending = True
                self.on_fail(" ".join(self.pieces))
        finally:
            self.done.set()
            self.stop_event.set()
            self._cleanup()

    def _cleanup(self) -> None:
        while True:
            try:
                kind, val = self.files.get_nowait()
            except queue.Empty:
                break
            if kind == "file":
                _remove(val)
        try:
            for name in os.listdir(self.dir):
                _remove(os.path.join(self.dir, name))
            os.rmdir(self.dir)
        except OSError:
            pass


def offline_reason_text(error: BaseException | None) -> str:
    """The pop-up text when no online voice worked and the Windows voice reads."""
    if isinstance(error, OnlineVoiceError):
        why = f"Голос Microsoft: {error.ms_reason}.\nГолос Google: {error.google_reason}."
    elif error is not None:
        why = f"Причина: {voice_failure_reason(error)}."
    else:
        why = "Причина: не удалось воспроизвести звук."
    return f"{why}\nЧитаю голосом Windows — он звучит менее естественно."


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------- the speaker the app uses

class Speaker:
    """Call speak/stop/speaking from the Tk thread. `post(fn, *args)` runs fn on the Tk thread;
    `notify(text)` shows a short note to the user (called on the Tk thread); `alert(title, text)` — a pop-up with
    the reason when an online voice did not work (Tk thread)."""

    def __init__(self, get_settings: Callable[[], object] | None = None,
                 post: Callable | None = None, notify: Callable[[str], None] | None = None,
                 alert: Callable[[str, str], None] | None = None):
        self._settings = get_settings or (lambda: None)
        self._post = post or (lambda fn, *a: fn(*a))
        self._notify = notify or (lambda text: None)
        self._alert = alert or (lambda title, text: None)
        self.windows = WindowsVoice()
        self.online = OnlineVoice()
        self._run: _NeuralRun | None = None

    def _opt(self, name, default):
        return getattr(self._settings(), name, default)

    def speak(self, text: str, lang: str) -> None:
        self.stop()
        text = (text or "").strip()
        if not text:
            return
        engine = self._opt("tts_engine", "neural")
        voice = neural_voice(lang, self._opt("tts_voice", "female")) if engine == "neural" else None
        if voice is None:
            self._speak_windows(text, lang)
            return
        run = _NeuralRun(split_for_speech(text), voice, int(self._opt("tts_rate", 0)),
                         on_fail=lambda rest: self._post(self._fallback, run, rest, lang), synth=self.online)
        noted = []

        def switched(reason: str = ""):     # Google reads instead of Microsoft: say so once per reading
            if not noted:
                noted.append(True)
                self._post(self._note_if_current, run, MSG_GOOGLE)
                if reason:                  # Microsoft has just failed (not only resting): a pop-up with the reason
                    self._post(self._alert_if_current, run, TITLE_MS_FAILED,
                               f"Причина: {reason}.\nЧитаю голосом Google Переводчика.")
        self.online.on_switch = switched
        self._run = run
        run.start()

    def _note_if_current(self, run, text: str) -> None:
        if self._run is run and not run.user_stopped:
            self._notify(text)

    def _alert_if_current(self, run, title: str, text: str) -> None:
        if self._run is run and not run.user_stopped:
            self._alert(title, text)

    def _fallback(self, run: _NeuralRun, rest: str, lang: str) -> None:
        if self._run is not run or run.user_stopped:   # the user started or stopped something meanwhile
            return
        self._run = None
        self._notify(MSG_OFFLINE)
        self._alert(TITLE_ONLINE_FAILED, offline_reason_text(run.error))
        self._speak_windows(rest, lang)

    def _speak_windows(self, text: str, lang: str) -> None:
        try:
            self.windows.speak(text, lang)
        except VTError as e:
            log.warning("windows voice failed: %s", e)
            self._notify(str(e))
        except Exception:
            log.exception("windows voice failed")
            self._notify("Не удалось прочитать вслух")

    def stop(self) -> None:
        if self._run is not None:
            self._run.user_stopped = True
            self._run.stop()
            self._run = None
        self.windows.stop()

    def speaking(self) -> bool:
        if self._run is not None:
            if not self._run.done.is_set() or self._run.fallback_pending:
                return True
            self._run = None
        return self.windows.speaking()

    def has_voice(self, lang: str) -> bool:
        if self._opt("tts_engine", "neural") == "neural" and neural_voice(lang):
            return True
        return self.windows.has_voice(lang)
