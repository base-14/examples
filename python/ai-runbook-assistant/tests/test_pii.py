import pytest

from runbook_assistant.pii import scrub, scrub_content


def test_scrubs_email():
    assert "alice@example.com" not in scrub("contact alice@example.com now")
    assert "[email]" in scrub("contact alice@example.com now")


def test_scrubs_ip():
    assert "10.1.2.3" not in scrub("host 10.1.2.3 down")


def test_truncates():
    assert len(scrub("x" * 5000, limit=100)) <= 100


def test_scrub_content_reaches_nested_strings_and_keeps_the_shape():
    messages = (
        {
            "role": "assistant",
            "parts": (
                {"type": "text", "content": "mail ops@example.com"},
                {
                    "type": "tool_call",
                    "id": "call_1",
                    "name": "ping",
                    "arguments": {"host": "10.0.0.7", "retries": 2},
                },
            ),
        },
    )

    assert scrub_content(messages, limit=1000) == (
        {
            "role": "assistant",
            "parts": (
                {"type": "text", "content": "mail [email]"},
                {
                    "type": "tool_call",
                    "id": "call_1",
                    "name": "ping",
                    "arguments": {"host": "[ip]", "retries": 2},
                },
            ),
        },
    )


def test_scrub_content_caps_each_text_value():
    assert scrub_content(["x" * 50, {"content": "y" * 50}], limit=10) == (
        "x" * 10,
        {"content": "y" * 10},
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("call 415-555-0100 now", "call [phone] now"),
        ("call (415) 555-0100.", "call [phone]."),
        ("call +1 415.555.0100", "call [phone]"),
    ],
)
def test_scrubs_phone_numbers(text: str, expected: str) -> None:
    assert scrub(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "epoch 1735084800 and id 4155550100",
        "order ORD-415-555-0100 and build 1.415.555.0100",
        "version 2026.12.24 and 415-555-01000",
    ],
)
def test_leaves_ids_timestamps_and_versions_alone(text: str) -> None:
    assert scrub(text) == text
