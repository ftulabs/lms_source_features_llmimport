"""Lightweight JSON-backed localization loader."""

from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
from typing import Any

LOCALES_DIR = Path(__file__).resolve().parent / "locales"
DEFAULT_LOCALE = "en"


def available_locales() -> list[str]:
    return sorted(p.stem for p in LOCALES_DIR.glob("*.json"))


def normalize_locale(locale: str | None, fallback: str = DEFAULT_LOCALE) -> str:
    if not locale:
        return fallback
    primary = locale.split(",")[0].split(";")[0].strip().lower()
    short = primary.split("-")[0].split("_")[0]
    known = set(available_locales())
    if primary in known:
        return primary
    if short in known:
        return short
    return fallback if fallback in known else DEFAULT_LOCALE


@lru_cache(maxsize=16)
def load_catalog(locale: str) -> dict[str, Any]:
    code = normalize_locale(locale)
    path = LOCALES_DIR / f"{code}.json"
    if not path.is_file():
        path = LOCALES_DIR / f"{DEFAULT_LOCALE}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def get_text(key: str, locale: str | None = None, **kwargs: Any) -> str:
    """Resolve a dotted message key (e.g. 'errors.empty_upload') with English fallback."""
    code = normalize_locale(locale)
    value = _lookup(load_catalog(code), key)
    if value is None and code != DEFAULT_LOCALE:
        value = _lookup(load_catalog(DEFAULT_LOCALE), key)
    if not isinstance(value, str):
        return key
    return value.format(**kwargs) if kwargs else value


def _lookup(catalog: dict[str, Any], key: str) -> Any:
    cur: Any = catalog
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur
