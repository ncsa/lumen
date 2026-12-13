"""describe_connection_error: the one-line cause of an upstream connect failure."""
import httpx2
import openai

from lumen.services.llm import describe_connection_error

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
