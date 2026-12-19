# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tiny translation layer.

The English text is the message key (gettext style)::

    _("Monitors")                      # -> "Vöktanir" when Icelandic is active
    _("Deleted '{name}'.", name=n)     # placeholders use str.format

Translations live in ``app/locales/<code>.json`` as ``{"English text": "translation"}``.
A missing translation falls back to English, so adding a language never breaks the UI.
The active language is stored in a context variable, set per request by middleware
(see ``main.py``) and once at startup in the worker (``DEFAULT_LANGUAGE``).
"""

import json
from contextvars import ContextVar
from pathlib import Path

from .config import settings

LOCALES_DIR = Path(__file__).parent / "locales"

# code -> name shown in the language picker (in its own language)
LANGUAGES = {"en": "English", "is": "Íslenska"}

_catalogs: dict[str, dict[str, str]] = {
    code: json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    for code in LANGUAGES
    if (LOCALES_DIR / f"{code}.json").exists()
}

DEFAULT = settings.default_language if settings.default_language in LANGUAGES else "en"
_current: ContextVar[str] = ContextVar("language", default=DEFAULT)


def set_language(code: str) -> None:
    _current.set(code if code in LANGUAGES else DEFAULT)


def get_language() -> str:
    return _current.get()


def gettext(message: str, **kwargs) -> str:
    text = _catalogs.get(_current.get(), {}).get(message) or message
    return text.format(**kwargs) if kwargs else text


_ = gettext


def N_(message: str) -> str:  # noqa: N802
    """Mark a string for extraction without translating it yet (translate later with _())."""
    return message


def pick_language(cookie: str | None, accept_language: str | None, saved: str | None = None) -> str:
    """The language saved on the account wins, then the cookie, then the browser's
    Accept-Language header, then DEFAULT_LANGUAGE."""
    if saved in LANGUAGES:
        return saved
    if cookie in LANGUAGES:
        return cookie
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in LANGUAGES:
            return code
    return DEFAULT
