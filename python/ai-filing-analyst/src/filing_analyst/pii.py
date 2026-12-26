"""Best-effort PII scrubbing for captured GenAI content.

Frameworks record content in two shapes: structured values (mappings and sequences), as the
OpenAI instrumentations do, and JSON text, as Strands, ADK and MAF do. Both are walked so that
every string inside them is scrubbed, and a cap applies to each string on its own.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any


EMAIL_PATTERN = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
IPV4_PATTERN = re.compile(rf"(?<![\d.])(?:{_OCTET}\.){{3}}{_OCTET}(?!\d|\.\d)")
# North American numbers with separators. Bare digit runs are left alone, so ids,
# timestamps and version strings are not rewritten.
PHONE_PATTERN = re.compile(
    r"(?<![\w.+-])(?:\+?1[-\s])?(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?![\w-]|\.\d)"
)
BEARER_PATTERN = re.compile(r"(?i)bearer\s+[a-z0-9._-]+")
API_KEY_PATTERN = re.compile(r"\b(?:sk-|key-)[A-Za-z0-9]{8,}\b")


def scrub(text: str, limit: int | None = None) -> str:
    text = EMAIL_PATTERN.sub("[email]", text)
    text = IPV4_PATTERN.sub("[ip]", text)
    text = PHONE_PATTERN.sub("[phone]", text)
    text = BEARER_PATTERN.sub("[token]", text)
    text = API_KEY_PATTERN.sub("[key]", text)
    return text if limit is None else text[:limit]


def scrub_content(value: object, limit: int | None = None) -> Any:
    """Every string in `value` scrubbed and capped at `limit`, keeping its shape. Mappings
    become dicts and other sequences become tuples."""
    if isinstance(value, str):
        return scrub(value, limit)
    if isinstance(value, Mapping):
        return {key: scrub_content(item, limit) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return tuple(scrub_content(item, limit) for item in value)
    return value


def scrub_attribute(value: object, limit: int | None = None) -> Any:
    """A content attribute scrubbed. JSON text holding an object or array is scrubbed value by
    value and written back as JSON; unchanged text is returned as it was. Any other string,
    including JSON cut short by the attribute length limit, is scrubbed as text."""
    if not isinstance(value, str):
        return scrub_content(value, limit)
    try:
        parsed = json.loads(value)
    except ValueError:
        return scrub(value, limit)
    if not isinstance(parsed, dict | list):
        return scrub(value, limit)
    scrubbed = json.dumps(scrub_content(parsed, limit))
    return value if scrubbed == json.dumps(parsed) else scrubbed
