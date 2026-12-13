"""describe_connection_error: the one-line cause of an upstream connect failure."""
import httpx2
import openai

from lumen.services.llm import (
    connection_error_may_hold_credentials,
    describe_connection_error,
    redact_url,
)

_REQUEST = httpx2.Request("POST", "http://unresolvable.invalid/v1/chat/completions")
_DNS_FAILURE = "[Errno -2] Name or service not known"


def _chained(cause):
    """Raise APIConnectionError from ``cause`` the way the openai client does."""
    try:
        try:
            raise cause
        except Exception as inner:
            raise openai.APIConnectionError(request=_REQUEST) from inner
    except openai.APIConnectionError as exc:
        return exc


def test_returns_the_innermost_message_of_the_chain():
    exc = _chained(httpx2.ConnectError(_DNS_FAILURE))
    assert str(exc) == "Connection error."
    assert describe_connection_error(exc) == _DNS_FAILURE


def test_follows_the_chain_through_every_wrapper():
    # httpcore error -> httpx error -> openai error, as in the reported log.
    try:
        try:
            raise OSError(_DNS_FAILURE)
        except OSError as root:
            raise httpx2.ConnectError(_DNS_FAILURE.upper()) from root
    except httpx2.ConnectError as middle:
        exc = _chained(middle)
    assert describe_connection_error(exc) == _DNS_FAILURE


def test_timeout_says_timed_out():
    exc = openai.APITimeoutError(request=_REQUEST)
    exc.__cause__ = httpx2.ReadTimeout("The read operation timed out")
    assert describe_connection_error(exc) == "timed out"


def test_no_cause_returns_the_exception_message():
    exc = openai.APIConnectionError(request=_REQUEST)
    assert describe_connection_error(exc) == "Connection error."


def test_empty_innermost_message_falls_back_to_the_class_name():
    exc = _chained(httpx2.ConnectError(""))
    assert describe_connection_error(exc) == "ConnectError"


def test_a_cause_cycle_terminates():
    a = ValueError("a")
    b = ValueError("b")
    a.__cause__ = b
    b.__cause__ = a
    assert describe_connection_error(a) == "b"


_SENTINEL = "SENTINEL-api-key-7f3a"


def _illegal_header_chain():
    """The chain the SDK raises for an API key h11 refuses to send."""
    header_error = f"Illegal header value b'Bearer {_SENTINEL} '"
    try:
        try:
            raise ValueError(header_error)
        except ValueError as root:
            raise httpx2.LocalProtocolError(header_error) from root
    except httpx2.LocalProtocolError as middle:
        return _chained(middle)


def test_illegal_header_value_never_quotes_the_key():
    exc = _illegal_header_chain()
    assert connection_error_may_hold_credentials(exc)
    description = describe_connection_error(exc)
    assert _SENTINEL not in description
    assert description == "invalid request header (check the endpoint's API key)"


def test_dns_failure_is_not_treated_as_holding_credentials():
    exc = _chained(httpx2.ConnectError(_DNS_FAILURE))
    assert not connection_error_may_hold_credentials(exc)


def test_header_text_alone_marks_the_chain_sensitive():
    exc = _chained(RuntimeError("bad header: Authorization"))
    assert connection_error_may_hold_credentials(exc)


def test_redact_url_strips_credentials_and_query_values():
    url = f"https://user:{_SENTINEL}@llm.example.org:8443/v1?api-key={_SENTINEL}&x=#frag"
    assert redact_url(url) == "https://llm.example.org:8443/v1?api-key=***&x=***"


def test_redact_url_keeps_query_names_on_one_line():
    redacted = redact_url("http://host/v1?x%0Ay=secret&a%20b=1")
    assert redacted == "http://host/v1?x%0Ay=***&a%20b=***"
    assert "\n" not in redacted
    assert "secret" not in redacted


def test_redact_url_keeps_a_plain_url():
    assert redact_url("http://localhost:9999/v1") == "http://localhost:9999/v1"


def test_redact_url_keeps_ipv6_brackets():
    assert redact_url("http://[::1]:8000/v1") == "http://[::1]:8000/v1"


def test_redact_url_unparseable():
    assert redact_url("http://host:notaport/v1") == "<unparseable url>"
