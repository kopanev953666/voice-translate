"""Microphone recording (sounddevice, imported lazily) and pure helpers for PCM16 mono audio."""

from __future__ import annotations

import threading
from typing import Callable

import numpy as np

from .errors import AudioError

MSG_NO_MIC = "Микрофон не найден или занят"
MIN_SPEECH_SECONDS = 0.3


def duration_seconds(pcm: bytes, sample_rate: int = 16000) -> float:
    return (len(pcm) // 2) / float(sample_rate)


def is_silent(pcm: bytes, threshold: int = 300, sample_rate: int = 16000) -> bool:
    if duration_seconds(pcm, sample_rate) < MIN_SPEECH_SECONDS:
        return True
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float64)
    rms = float(np.sqrt(np.mean(samples * samples)))
    return rms < threshold


class Recorder:
    def __init__(self, sample_rate: int = 16000, max_seconds: int = 120,
                 on_autostop: Callable[[], None] | None = None):
        self.sample_rate = sample_rate
        self.max_seconds = max_seconds
        self.on_autostop = on_autostop
        self._stream = None
        self._chunks: list[bytes] = []
        self._frames = 0
        self._limit_hit = False
        self._lock = threading.Lock()

    @property
    def recording(self) -> bool:
        return self._stream is not None

    def _max_frames(self) -> int:
        return int(self.max_seconds * self.sample_rate)

    def _callback(self, indata, frames, time_info, status) -> None:
        fire = False
        with self._lock:
            if self._limit_hit:
                return
            room = self._max_frames() - self._frames
            data = np.asarray(indata, dtype=np.int16).reshape(-1)[:max(room, 0)]
            self._chunks.append(data.astype("<i2").tobytes())
            self._frames += len(data)
            if self._frames >= self._max_frames():
                self._limit_hit = True
                fire = True
        if fire and self.on_autostop is not None:
            # never stop the stream from inside its own callback
            threading.Thread(target=self.on_autostop, daemon=True).start()

    def start(self) -> None:
        if self._stream is not None:
            return
        with self._lock:
            self._chunks = []
            self._frames = 0
            self._limit_hit = False
        try:
            import sounddevice as sd
            stream = sd.InputStream(samplerate=self.sample_rate, channels=1, dtype="int16",
                                    callback=self._callback)
            stream.start()
        except Exception:
            raise AudioError(MSG_NO_MIC) from None
        self._stream = stream

    def stop(self) -> bytes:
        stream, self._stream = self._stream, None
        if stream is None:
            return b""
        try:
            stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass
        with self._lock:
            pcm = b"".join(self._chunks)
            self._chunks = []
        return pcm
