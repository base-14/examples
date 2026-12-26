import json

import pytest

from filing_analyst.pii import scrub, scrub_attribute, scrub_content


PII_TEXT = "Send it to jane.doe@example.com from 10.20.30.40"


def test_scrub_replaces_email_ip_token_and_key() -> None:
    text = f"{PII_TEXT} with Bearer abc.def and sk-ABCDEFGH1234"
    assert scrub(text) == "Send it to [email] from [ip] with [token] and [key]"


def test_scrub_content_reaches_every_string_in_nested_parts() -> None:
    messages = (
        {"role": "user", "parts": ({"type": "text", "content": PII_TEXT},)},
        {
            "role": "assistant",
            "parts": (
                {"type": "text", "content": "Looking it up."},
                {
                    "type": "tool_call",
                    "name": "query_facts",
                    "arguments": {"concept": "net_income", "notes": [PII_TEXT]},
                },
            ),
        },
    )
    scrubbed = scrub_content(messages)
    assert "example.com" not in str(scrubbed)
    assert "10.20.30.40" not in str(scrubbed)
    assert scrubbed[1]["parts"][1]["arguments"]["notes"] == ("Send it to [email] from [ip]",)
    assert scrubbed[1]["parts"][0]["content"] == "Looking it up."


def test_an_ip_next_to_text_is_scrubbed_and_a_longer_dotted_number_is_not() -> None:
    assert scrub("host10.20.30.40x") == "host[ip]x"
    assert scrub("version 1.2.3.4.5") == "version 1.2.3.4.5"


def test_an_ip_at_sentence_end_is_scrubbed() -> None:
    assert scrub("The request came from 10.0.0.1.") == "The request came from [ip]."


@pytest.mark.parametrize("text", ["code 256.1.1.1", "range 10.0.0.300", "build 1.2.3.4.5"])
def test_dotted_numbers_that_are_not_ipv4_addresses_are_kept(text: str) -> None:
    assert scrub(text) == text


def test_scrub_content_caps_each_string_on_its_own() -> None:
    scrubbed = scrub_content(({"content": "a" * 30}, {"content": "b" * 30}), limit=10)
    assert scrubbed == ({"content": "a" * 10}, {"content": "b" * 10})


def test_scrub_content_keeps_numbers_and_booleans() -> None:
    assert scrub_content({"value": -47479000, "ok": True, "missing": None}) == {
        "value": -47479000,
        "ok": True,
        "missing": None,
    }


def test_json_text_is_scrubbed_value_by_value_and_stays_json() -> None:
    text = json.dumps([{"role": "user", "parts": [{"type": "text", "content": PII_TEXT}]}])
    scrubbed = scrub_attribute(text, limit=1000)
    assert json.loads(scrubbed)[0]["parts"][0]["content"] == "Send it to [email] from [ip]"


def test_json_text_is_capped_per_text_value() -> None:
    text = json.dumps([{"content": "a" * 40}, {"content": "b" * 40}])
    assert json.loads(scrub_attribute(text, limit=5)) == [
        {"content": "aaaaa"},
        {"content": "bbbbb"},
    ]


def test_clean_json_text_is_returned_unchanged() -> None:
    text = '[{"role":"user","parts":[{"type":"text","content":"Workiva revenue"}]}]'
    assert scrub_attribute(text, limit=1000) is text


def test_json_cut_short_is_scrubbed_as_text() -> None:
    text = json.dumps([{"content": PII_TEXT}])[:-3]
    scrubbed = scrub_attribute(text)
    assert "example.com" not in scrubbed
    assert "10.20.30.40" not in scrubbed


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
