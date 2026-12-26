from content_quality.pii import scrub_content, scrub_pii


def test_scrubs_email() -> None:
    assert scrub_pii("Contact john@example.com for info") == "Contact [EMAIL] for info"


def test_scrubs_multiple_emails() -> None:
    text = "CC alice@test.org and bob@domain.com"
    result = scrub_pii(text)
    assert result.count("[EMAIL]") == 2
    assert "alice@" not in result


def test_scrubs_phone_with_dashes() -> None:
    assert scrub_pii("Call 555-123-4567") == "Call [PHONE]"


def test_scrubs_phone_with_dots() -> None:
    assert scrub_pii("Call 555.123.4567") == "Call [PHONE]"


def test_scrubs_phone_no_separators() -> None:
    assert scrub_pii("Call 5551234567") == "Call [PHONE]"


def test_scrubs_ssn() -> None:
    assert scrub_pii("SSN: 123-45-6789") == "SSN: [SSN]"


def test_scrubs_credit_card_with_spaces() -> None:
    assert scrub_pii("Card: 4111 1111 1111 1111") == "Card: [CARD]"


def test_scrubs_credit_card_with_dashes() -> None:
    assert scrub_pii("Card: 4111-1111-1111-1111") == "Card: [CARD]"


def test_scrubs_credit_card_no_separators() -> None:
    assert scrub_pii("Card: 4111111111111111") == "Card: [CARD]"


def test_scrubs_linkedin_url() -> None:
    assert scrub_pii("Profile: https://www.linkedin.com/in/john-doe") == "Profile: [LINKEDIN]"


def test_scrubs_linkedin_url_without_www() -> None:
    assert scrub_pii("See https://linkedin.com/in/jane-smith") == "See [LINKEDIN]"


def test_no_match_passthrough() -> None:
    text = "This is clean content with no PII."
    assert scrub_pii(text) == text


def test_empty_string() -> None:
    assert scrub_pii("") == ""


def test_multiple_pii_types() -> None:
    text = "Email john@test.com, call 555-123-4567, SSN 123-45-6789"
    result = scrub_pii(text)
    assert "[EMAIL]" in result
    assert "[PHONE]" in result
    assert "[SSN]" in result
    assert "john@" not in result
    assert "555-123" not in result
    assert "123-45" not in result


def test_scrubs_ipv4() -> None:
    assert scrub_pii("host 10.1.2.3 is down") == "host [IP] is down"


def test_scrub_content_reaches_nested_strings_and_keeps_the_shape() -> None:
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
                {"type": "text", "content": "mail [EMAIL]"},
                {
                    "type": "tool_call",
                    "id": "call_1",
                    "name": "ping",
                    "arguments": {"host": "[IP]", "retries": 2},
                },
            ),
        },
    )


def test_scrub_content_caps_each_text_value() -> None:
    assert scrub_content(["x" * 50, {"content": "y" * 50}], limit=10) == (
        "x" * 10,
        {"content": "y" * 10},
    )
