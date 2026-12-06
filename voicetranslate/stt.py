"""Speech recognition engines: Yandex SpeechKit v1, free Google (SpeechRecognition), offline Whisper."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Protocol

import requests

from . import whisper_setup
from .errors import AuthError, EmptySpeechError, NetworkError, RecognitionError
from .translate import MSG_BAD_KEY, MSG_NO_KEY

SAMPLE_RATE = 16000  # PCM16 mono little-endian
YANDEX_STT_URL = "https://stt.api.cloud.yandex.net/speech/v1/stt:recognize"
TIMEOUT = 30

MSG_EMPTY = "Речь не распознана"
MSG_NETWORK = "Нет связи с сервисом распознавания"
MSG_WHISPER_NOT_READY = "Распознавание на компьютере не установлено — выберите его в Настройках"

# SpeechKit v1 languages; anything else -> "auto"
_YANDEX_LANGS = {
    "ru": "ru-RU", "en": "en-US", "de": "de-DE", "fr": "fr-FR", "es": "es-ES",
    "it": "it-IT", "pt": "pt-PT", "pl": "pl-PL", "tr": "tr-TR", "kk": "kk-KZ",
}
_GOOGLE_LANGS = {
    "ru": "ru-RU", "en": "en-US", "uk": "uk-UA", "de": "de-DE", "fr": "fr-FR",
    "es": "es-ES", "it": "it-IT", "pt": "pt-BR", "pl": "pl-PL", "tr": "tr-TR",
    "zh": "zh-CN", "ja": "ja-JP", "ko": "ko-KR", "kk": "kk-KZ", "be": "be-BY",
}


class Recognizer(Protocol):
    name: str

    def recognize(self, pcm: bytes, lang: str) -> str: ...


def yandex_lang(code: str) -> str:
    return _YANDEX_LANGS.get(code, "auto")


def google_lang(code: str) -> str:
    return _GOOGLE_LANGS.get(code, code)


def split_pcm(pcm: bytes, max_seconds: float = 25.0, sample_rate: int = 16000) -> list[bytes]:
    step = max(int(max_seconds * sample_rate), 1) * 2  # whole samples -> even byte count
    usable = len(pcm) // 2 * 2
    return [pcm[i:i + step] for i in range(0, usable, step)]


class YandexRecognizer:
    name = "Yandex SpeechKit"

    def __init__(self, api_key: str, folder_id: str = ""):
        self._api_key = api_key
        self.folder_id = folder_id

    def __repr__(self) -> str:  # never expose the key
        return f"YandexRecognizer(folder_id={self.folder_id!r})"

    def _recognize_chunk(self, chunk: bytes, lang: str) -> str:
        params = {"lang": yandex_lang(lang), "format": "lpcm", "sampleRateHertz": SAMPLE_RATE}
        if self.folder_id:
            params["folderId"] = self.folder_id
        try:
            resp = requests.post(YANDEX_STT_URL, params=params, data=chunk,
                                 headers={"Authorization": f"Api-Key {self._api_key}"},
                                 timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout):
            raise NetworkError(MSG_NETWORK) from None
        except requests.RequestException:
            raise RecognitionError("Ошибка запроса к Yandex SpeechKit") from None
        if resp.status_code in (401, 403):
            raise AuthError(MSG_BAD_KEY)
        if resp.status_code != 200:
            raise RecognitionError(f"Yandex SpeechKit вернул ошибку (код {resp.status_code})")
        try:
            result = resp.json().get("result", "")
        except (ValueError, AttributeError):
            raise RecognitionError("Yandex SpeechKit вернул непонятный ответ") from None
        return result.strip() if isinstance(result, str) else ""

    def recognize(self, pcm: bytes, lang: str) -> str:
        if not self._api_key:
            raise AuthError(MSG_NO_KEY)
        parts = [self._recognize_chunk(c, lang) for c in split_pcm(pcm, 25.0, SAMPLE_RATE)]
        text = " ".join(p for p in parts if p)
        if not text:
            raise EmptySpeechError(MSG_EMPTY)
        return text


class GoogleRecognizer:
    name = "Google (бесплатный)"

    def recognize(self, pcm: bytes, lang: str) -> str:
        try:
            import speech_recognition as sr
        except ImportError:
            raise RecognitionError("Не установлен модуль SpeechRecognition — переустановите программу") from None
        audio = sr.AudioData(pcm, SAMPLE_RATE, 2)
        recognizer = sr.Recognizer()
        recognizer.operation_timeout = TIMEOUT
        try:
            text = recognizer.recognize_google(audio, language=google_lang(lang))
        except sr.UnknownValueError:
            raise EmptySpeechError(MSG_EMPTY) from None
        except (sr.RequestError, OSError):
            # OSError covers socket timeouts while reading the response (TimeoutError)
            raise NetworkError(MSG_NETWORK) from None
        text = (text or "").strip() if isinstance(text, str) else ""
        if not text:
            raise EmptySpeechError(MSG_EMPTY)
        return text


_whisper_models: dict[tuple[str, str], object] = {}
_whisper_lock = threading.Lock()


class WhisperRecognizer:
    name = "Whisper (на компьютере)"

    def __init__(self, model_size: str, models_dir: Path):
        self.model_size = model_size
        self.models_dir = Path(models_dir)

    def _model(self):
        if not whisper_setup.is_installed() or not whisper_setup.model_ready(self.model_size, self.models_dir):
            raise RecognitionError(MSG_WHISPER_NOT_READY)
        key = (self.model_size, str(self.models_dir))
        with _whisper_lock:
            model = _whisper_models.get(key)
            if model is None:
                try:
                    from faster_whisper import WhisperModel
                    model = WhisperModel(str(whisper_setup.model_dir(self.model_size, self.models_dir)),
                                         device="cpu", compute_type="int8")
                except ImportError:
                    raise RecognitionError(MSG_WHISPER_NOT_READY) from None
                except Exception:
                    raise RecognitionError("Не удалось загрузить модель Whisper — скачайте её заново в Настройках") from None
                _whisper_models[key] = model
        return model

    def recognize(self, pcm: bytes, lang: str) -> str:
        import numpy as np

        model = self._model()
        audio = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        try:
            segments, _info = model.transcribe(audio, language=lang or None)
            text = " ".join(s.text.strip() for s in segments if s.text and s.text.strip())
        except Exception:
            raise RecognitionError("Ошибка распознавания на компьютере") from None
        if not text:
            raise EmptySpeechError(MSG_EMPTY)
        return text


def make_recognizer(s) -> Recognizer:
    if s.stt_engine == "yandex":
        return YandexRecognizer(s.yandex_api_key, s.yandex_folder_id)
    if s.stt_engine == "whisper":
        from .config import MODELS_DIR
        return WhisperRecognizer(s.whisper_model, MODELS_DIR)
    return GoogleRecognizer()
