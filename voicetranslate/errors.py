"""Exceptions raised by engine modules. str(e) is a ready user-facing message in Russian."""


class VTError(Exception):
    """Base error; the message is shown to the user as is."""


class AudioError(VTError):
    """Microphone problems."""


class RecognitionError(VTError):
    """Speech recognition failed."""


class EmptySpeechError(RecognitionError):
    """Silence or nothing recognized."""


class TranslationError(VTError):
    """Translation failed."""


class AuthError(VTError):
    """API key missing or rejected (401/403) by any Yandex service."""


class NetworkError(VTError):
    """No connection or timeout."""


class InsertError(VTError):
    """Inserting text into the target window failed."""
