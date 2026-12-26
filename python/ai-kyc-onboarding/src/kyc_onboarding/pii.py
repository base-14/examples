"""Best-effort PII scrubbing for the content Pydantic AI captures on its spans.

Pydantic AI records content as JSON text. JSON holding an object or array is scrubbed value by
value and written back as JSON, so an escape such as `\\n` is never read as part of an address.
"""

import json
import re
from collections.abc import Mapping, Sequence

from opentelemetry.util.types import AttributeValue


EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Each octet 0-255. A dotted quad inside a longer dotted number, such as a five-part version
# string, is left alone.
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
IPV4_PATTERN = re.compile(rf"(?<!\d\.)\b(?:{_OCTET}\.){{3}}{_OCTET}\b(?!\.\d)")
# North American numbers with separators. Bare digit runs are left alone, so ids, timestamps
# and registration numbers are not rewritten.
PHONE_PATTERN = re.compile(
    r"(?<![\w.+-])(?:\+?1[-\s])?(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?![\w-]|\.\d)"
)

CONTENT_ATTRIBUTES = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "pydantic_ai.all_messages",
    "pydantic_ai.instructions",
    "final_result",
)


def scrub(text: str) -> str:
    text = EMAIL_PATTERN.sub("[EMAIL]", text)
    text = IPV4_PATTERN.sub("[IP]", text)
    return PHONE_PATTERN.sub("[PHONE]", text)


def _scrub_value(value: object) -> object:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, Mapping):
        return {key: _scrub_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return [_scrub_value(item) for item in value]
    return value


def _scrub_text(text: str) -> str:
    try:
        parsed = json.loads(text)
    except ValueError:
        return scrub(text)
    if not isinstance(parsed, dict | list):
        return scrub(text)
    scrubbed = _scrub_value(parsed)
    return text if scrubbed == parsed else json.dumps(scrubbed, ensure_ascii=False)


def scrub_attribute(value: AttributeValue) -> AttributeValue:
    """A content attribute with every string in it scrubbed. Unchanged text is returned as it
    was."""
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, Sequence) and all(isinstance(item, str) for item in value):
        return [_scrub_text(str(item)) for item in value]
    return value


def _as_comparable(value: AttributeValue) -> object:
    return (
        value if isinstance(value, str) else tuple(value) if isinstance(value, Sequence) else value
    )


def scrubbed_content_attributes(
    attributes: Mapping[str, AttributeValue],
) -> dict[str, AttributeValue]:
    """The content attributes whose scrubbed value differs from the recorded one."""
    changed: dict[str, AttributeValue] = {}
    for key in CONTENT_ATTRIBUTES:
        value = attributes.get(key)
        if value is None:
            continue
        scrubbed = scrub_attribute(value)
        if _as_comparable(scrubbed) != _as_comparable(value):
            changed[key] = scrubbed
    return changed


def scrubbed_attributes(attributes: Mapping[str, AttributeValue]) -> dict[str, AttributeValue]:
    """Every attribute whose scrubbed value differs from the recorded one, whatever its key.
    Used for span events, where Pydantic AI writes exception messages and input
    transformations that can quote captured content."""
    changed: dict[str, AttributeValue] = {}
    for key, value in attributes.items():
        scrubbed = scrub_attribute(value)
        if _as_comparable(scrubbed) != _as_comparable(value):
            changed[key] = scrubbed
    return changed
