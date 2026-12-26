"""Best-effort PII scrubbing for opt-in telemetry content."""

import re
from collections.abc import Mapping, Sequence


_EMAIL = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# North American numbers with separators. Bare digit runs are left alone, so ids,
# timestamps and version strings are not rewritten.
_PHONE = re.compile(
    r"(?<![\w.+-])(?:\+?1[-\s])?(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?![\w-]|\.\d)"
)
_BEARER = re.compile(r"(?i)bearer\s+[a-z0-9._-]+")
_APIKEY = re.compile(r"\b(sk-|key-)[A-Za-z0-9]{8,}\b")


def scrub(text: str, limit: int = 1000) -> str:
    if not text:
        return ""
    text = _EMAIL.sub("[email]", text)
    text = _IPV4.sub("[ip]", text)
    text = _PHONE.sub("[phone]", text)
    text = _BEARER.sub("[token]", text)
    text = _APIKEY.sub("[key]", text)
    return text[:limit]


def scrub_content(value: object, limit: int | None = None) -> object:
    """Scrubs every string in structured content, keeping its shape.

    Mappings become dicts and other sequences become tuples. `limit` caps each
    string on its own; with no limit the strings keep their length.
    """
    if isinstance(value, str):
        return scrub(value, limit=len(value) if limit is None else limit)
    if isinstance(value, Mapping):
        return {key: scrub_content(item, limit) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return tuple(scrub_content(item, limit) for item in value)
    return value
