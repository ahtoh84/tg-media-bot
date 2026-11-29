"""Persistent per-chat UI language preference (English / Simplified Chinese).

Stores ``chat_id -> "en" | "zh"`` in a JSON file (``LANGUAGE_FILE``) so the
setting survives container restarts and rebuilds; when no file is configured
the store operates in memory only.
"""

import json
from pathlib import Path
from typing import Optional

from ..i18n import normalize_language, resolve_language
from ..utils.logger import get_logger

logger = get_logger()


class LanguageStore:
    """chat_id -> language code ('en' or 'zh'), optionally file-backed."""

    def __init__(self, path: str = "", default_language: str = "en"):
        self._path: Optional[Path] = Path(path) if path else None
        self._default: str = resolve_language(default_language)
        self._languages: dict[int, str] = {}
        self._load()

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                loaded: dict[int, str] = {}
                for k, v in data.items():
                    norm = normalize_language(v)
                    if norm:
                        loaded[int(k)] = norm
                self._languages = loaded
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
            logger.error(f"Could not read language file {self._path}: {e}")

    def get(self, chat_id: Optional[int]) -> str:
        """Return the chat's language ('en' or 'zh'), or the configured default."""
        if chat_id is None:
            return self._default
        return self._languages.get(chat_id, self._default)

    def set(self, chat_id: int, lang: str) -> str:
        """Set a chat's language and persist. Raises ValueError on unsupported code."""
        norm = normalize_language(lang)
        if not norm:
            raise ValueError(f"Unsupported language: {lang}")
        if self._languages.get(chat_id) != norm:
            self._languages[chat_id] = norm
            self._persist()
            logger.info("Chat language changed", chat_id=chat_id, language=norm)
        return norm

    def all_chats(self) -> dict[int, str]:
        """Return a snapshot of all explicitly configured chat languages."""
        return dict(self._languages)

    def _persist(self) -> None:
        if not self._path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._languages), encoding="utf-8")
        except OSError as e:
            logger.error(f"Could not write language file {self._path}: {e}")


_language_store: Optional[LanguageStore] = None


def get_language_store() -> LanguageStore:
    """Get the global language store instance."""
    global _language_store
    if _language_store is None:
        from ..config import get_settings
        settings = get_settings()
        _language_store = LanguageStore(
            getattr(settings, "language_file", ""),
            default_language=getattr(settings, "default_language", "en"),
        )
    return _language_store
