"""Translation engines: Yandex Cloud Translate v2; free = Google gtx endpoint with MyMemory as its backup
(Google sometimes answers 429 "too many requests" for hours); Auto = Yandex -> free."""

from __future__ import annotations

from typing import Protocol

import requests

from .errors import AuthError, NetworkError, TranslationError, VTError

YANDEX_TRANSLATE_URL = "https://translate.api.cloud.yandex.net/translate/v2/translate"
FREE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"
MYMEMORY_CHUNK = 450       # MyMemory accepts up to 500 characters per request
TIMEOUT = 15

MSG_NO_KEY = "Не задан ключ Yandex Cloud — откройте Настройки"
MSG_BAD_KEY = "Ключ Yandex Cloud не подошёл"
MSG_NETWORK = "Нет связи с сервисом перевода"


class Translator(Protocol):
    name: str

    def translate(self, text: str, source: str, target: str) -> str: ...


class YandexTranslator:
    name = "Яндекс"

    def __init__(self, api_key: str, folder_id: str = ""):
        self._api_key = api_key
        self.folder_id = folder_id

    def __repr__(self) -> str:  # never expose the key
        return f"YandexTranslator(folder_id={self.folder_id!r})"

    def translate(self, text: str, source: str, target: str) -> str:
        if not self._api_key:
            raise AuthError(MSG_NO_KEY)
        body = {"sourceLanguageCode": source, "targetLanguageCode": target, "texts": [text]}
        if self.folder_id:
            body["folderId"] = self.folder_id
        try:
            resp = requests.post(
                YANDEX_TRANSLATE_URL,
                headers={"Authorization": f"Api-Key {self._api_key}"},
                json=body,
                timeout=TIMEOUT,
            )
        except (requests.ConnectionError, requests.Timeout):
            raise NetworkError(MSG_NETWORK) from None
        except requests.RequestException:
            raise TranslationError("Ошибка запроса к Яндекс Переводчику") from None
        if resp.status_code in (401, 403):
            raise AuthError(MSG_BAD_KEY)
        if resp.status_code != 200:
            raise TranslationError(f"Яндекс Переводчик вернул ошибку (код {resp.status_code})")
        try:
            return "".join(item["text"] for item in resp.json()["translations"])
        except (ValueError, KeyError, TypeError):
            raise TranslationError("Яндекс Переводчик вернул непонятный ответ") from None


class GoogleFreeTranslator:
    name = "Google"

    def translate(self, text: str, source: str, target: str) -> str:
        params = {"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text}
        try:
            resp = requests.get(FREE_TRANSLATE_URL, params=params, timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout):
            raise NetworkError(MSG_NETWORK) from None
        except requests.RequestException:
            raise TranslationError("Ошибка запроса к Google") from None
        if resp.status_code == 429:
            raise TranslationError("Google временно отказывает: слишком много запросов (код 429)")
        if resp.status_code != 200:
            raise TranslationError(f"Google вернул ошибку (код {resp.status_code})")
        try:
            segments = resp.json()[0]
            return "".join(seg[0] for seg in segments if seg and isinstance(seg[0], str))
        except (ValueError, KeyError, IndexError, TypeError):
            raise TranslationError("Google вернул непонятный ответ") from None


def split_for_limit(text: str, limit: int = MYMEMORY_CHUNK) -> list[str]:
    """Cut text into pieces <= limit characters, preferring sentence ends, then spaces."""
    text = text.strip()
    pieces: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = max(window.rfind(". "), window.rfind("! "), window.rfind("? "), window.rfind("\n"))
        if cut > 0:
            cut += 1
        else:
            cut = window.rfind(" ")
            if cut <= 0:
                cut = limit
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return pieces


class MyMemoryTranslator:
    """Free MyMemory API, no key (about 5000 characters a day per computer)."""
    name = "MyMemory"

    def _one(self, text: str, source: str, target: str) -> str:
        try:
            resp = requests.get(MYMEMORY_URL, params={"q": text, "langpair": f"{source}|{target}"}, timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout):
            raise NetworkError(MSG_NETWORK) from None
        except requests.RequestException:
            raise TranslationError("Ошибка запроса к MyMemory") from None
        if resp.status_code == 429:
            raise TranslationError("MyMemory: дневной лимит бесплатных переводов исчерпан")
        if resp.status_code != 200:
            raise TranslationError(f"MyMemory вернул ошибку (код {resp.status_code})")
        try:
            data = resp.json()
            out = data["responseData"]["translatedText"]
            status = int(data.get("responseStatus", 200))
        except (ValueError, KeyError, TypeError):
            raise TranslationError("MyMemory вернул непонятный ответ") from None
        if data.get("quotaFinished") or status == 429 or (isinstance(out, str) and out.startswith("MYMEMORY WARNING")):
            raise TranslationError("MyMemory: дневной лимит бесплатных переводов исчерпан")
        if status != 200 or not isinstance(out, str) or not out.strip():
            raise TranslationError(f"MyMemory не смог перевести (код {status})")
        return out

    def translate(self, text: str, source: str, target: str) -> str:
        """Lines are kept: they go in batches of up to MYMEMORY_CHUNK characters; a longer line is cut."""
        from .reply_translate import translate_lines

        def piece(chunk: str) -> str:
            if len(chunk) <= MYMEMORY_CHUNK:
                return self._one(chunk, source, target)
            return " ".join(self._one(p, source, target) for p in split_for_limit(chunk))

        lines = text.strip().split("\n")
        if len(lines) == 1:
            return piece(lines[0])
        return "\n".join(translate_lines(lines, piece, MYMEMORY_CHUNK))


class FreeTranslator:
    """Free translation without a key: Google first, MyMemory if Google refuses."""
    name = "бесплатный"

    def __init__(self, engines: list | None = None):
        self.engines = engines if engines is not None else [GoogleFreeTranslator(), MyMemoryTranslator()]
        self.last_used: str = ""

    def translate(self, text: str, source: str, target: str) -> str:
        errors: list[tuple[str, VTError]] = []
        for engine in self.engines:
            try:
                result = engine.translate(text, source, target)
            except VTError as e:
                errors.append((engine.name, e))
                continue
            note = f", {errors[0][0]} недоступен" if errors else ""
            self.last_used = f"{self.name} ({engine.name}{note})"
            return result
        last = errors[-1][1]
        if len(errors) == 1:
            raise last
        raise type(last)("Бесплатные переводчики недоступны — " + "; ".join(f"{n}: {e}" for n, e in errors)) from None


class AutoTranslator:
    name = "авто"

    def __init__(self, primary: Translator | None, fallback: Translator):
        self.primary = primary
        self.fallback = fallback
        self.last_used: str = ""

    def translate(self, text: str, source: str, target: str) -> str:
        if self.primary is not None:
            try:
                result = self.primary.translate(text, source, target)
                self.last_used = self.primary.name
                return result
            except VTError as e:
                try:
                    result = self.fallback.translate(text, source, target)
                except VTError as e2:
                    raise type(e2)(f"{self.primary.name}: {e}; {self.fallback.name}: {e2}") from None
                used = getattr(self.fallback, "last_used", "") or self.fallback.name
                self.last_used = f"{used} ({self.primary.name} недоступен: {e})"
                return result
        result = self.fallback.translate(text, source, target)
        self.last_used = getattr(self.fallback, "last_used", "") or self.fallback.name
        return result


def make_translator(s) -> Translator:
    if s.translator == "yandex":
        return YandexTranslator(s.yandex_api_key, s.yandex_folder_id)
    if s.translator == "free":
        return FreeTranslator()
    primary = YandexTranslator(s.yandex_api_key, s.yandex_folder_id) if s.yandex_api_key else None
    return AutoTranslator(primary, FreeTranslator())


def translate_text(t: Translator, text: str, source: str, target: str) -> str:
    if not text or not text.strip() or source == target:
        return text
    return t.translate(text, source, target)
