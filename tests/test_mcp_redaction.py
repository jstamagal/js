"""What a server's configuration says is a credential is masked in what the
server sends back, as written and percent-encoded, and nothing else is."""
from __future__ import annotations

import pytest

from js.mcp.redaction import REDACTED, redactor
from js.mcp_config import MCPServer


def redact(value, **fields):
    return redactor(MCPServer("s", "s", "stdio", **fields))(value)


def test_env_is_masked_by_name_and_every_header():
    fields = {"env": {"API_KEY": "k-123", "DISPLAY": ":77", "MODE": "json", "AUTHOR": "words", "KEYBOARD_LAYOUT": "on"},
              "headers": {"X-Access-Token": "t-456", "X-Label": "safe words", "X-Version": "7"}}
    shown = redact({"k-123": ["t-456", 7, None], "note": "json on :77, safe words, words"}, **fields)
    assert shown == {REDACTED: [REDACTED, 7, None], "note": f"json on :77, {REDACTED}, words"}


def test_the_credential_of_an_authorization_value_is_masked_alone():
    shown = redact("Bearer echoes xyz789 and abc123",
                   headers={"Authorization": "Bearer abc123"}, env={"remoteAuthKeyId": "Bot xyz789"})
    assert shown == f"Bearer echoes {REDACTED} and {REDACTED}"


@pytest.mark.parametrize("args", [
    ("--token", "abc", "serve", "-v"), ("--token=abc", "serve", "-v"),
    ("--header", "Authorization: Bearer abc", "serve", "-v"), ("postgres://user:abc@host/db", "serve", "-v"),
])
def test_a_credential_in_an_argument_is_masked(args):
    assert redact("say abc while we serve -v", args=args) == f"say {REDACTED} while we serve -v"


def test_image_tags_volumes_and_a_password_that_is_the_user_name_are_no_credentials():
    args = ("run", "-v", "/home/u/secrets:/data", "mcp/token-counter:1", "postgresql://postgres:postgres@localhost/db")
    text = "10 items in /data, owned by postgres"
    assert redact(text, args=args) == text


def test_a_credential_query_field_is_masked():
    url = "http://127.0.0.1:1/mcp?api_key=QUERY_TOKEN_9876&plain=ok"
    assert redact("saw QUERY_TOKEN_9876, ok", url=url) == f"saw {REDACTED}, ok"


@pytest.mark.parametrize("configured, encoded", [
    ("a:b", "a%3Ab"), ("a/b", "a%2Fb"), ("a+b", "a%2Bb"), ("50% a", "50%25%20a"),
])
def test_the_percent_encoded_form_is_masked_too(configured, encoded):
    assert redact(f"{configured} or ?t={encoded}.", env={"TOKEN": configured}) == f"{REDACTED} or ?t={REDACTED}."


@pytest.mark.parametrize("text", [
    "a+b", "a%2Bb", "a%252Bb", "100% a+b", "a+b and a%2bb", "a b", "x+a+b+y", "50%+a b", "a%252bb",
])
def test_a_secret_is_found_with_and_without_an_escape_beside_it(text):
    shown = redact(text, env={"TOKEN": "a+b"})
    assert REDACTED in shown
    assert not any(form in shown for form in ("a+b", "a%2Bb", "a%2bb", "a%252Bb", "a%252bb", "a b"))


@pytest.mark.parametrize("first, second", [("abc", "abcdef"), ("abcdef", "abc")])
def test_a_credential_goes_before_a_shorter_one_inside_it(first, second):
    env = {"KEY_ONE": first, "KEY_TWO": second}
    assert redact("key=abcdef prefix=abc", env=env) == f"key={REDACTED} prefix={REDACTED}"


def test_without_credentials_a_result_is_passed_on_as_it_is():
    value = {"text": "%25" * 100_000}
    assert redact(value, env={"MODE": "x"}) is value
