"""The Helm chart renders the per-endpoint `rate_limiting` keys into config.yaml.

`chat` is the preferred key; the deprecated `limit` still renders as `chat` and
setting both fails. `embedding` and `audio` render only when set (unset, the app
gives them their own bucket of the chat size). The schema rejects unknown keys,
non-string values and strings flask-limiter cannot parse (it would silently drop
them and leave the routes uncapped).

Reuses `_render` from test_chart_migration, so this module skips without helm
outside CI and fails in CI.
"""
import re
import subprocess

import pytest
import yaml

from tests.unit.test_chart_migration import _render


def _rate_limiting(extra=None):
    docs = _render(extra)
    secret = docs[("Secret", "rel-lumen-config")]
    return yaml.safe_load(secret["stringData"]["config.yaml"])["rate_limiting"]


def test_defaults_render_chat_only():
    assert _rate_limiting() == {"chat": "30 per minute"}


def test_defaults_with_redis_add_storage_url():
    assert _rate_limiting({"redis.url": "redis://cache:6379/0"}) == {
        "chat": "30 per minute",
        "storage_url": "redis://cache:6379/0",
    }


def test_embedding_and_audio_render_when_set():
    assert _rate_limiting({
        "config.rateLimiting.chat": "120 per minute",
        "config.rateLimiting.embedding": "500 per minute",
        "config.rateLimiting.audio": "20 per minute",
    }) == {"chat": "120 per minute", "embedding": "500 per minute", "audio": "20 per minute"}


def test_every_limits_format_renders():
    """The schema pattern accepts what limits.parse_many accepts, not just "N per unit"."""
    assert _rate_limiting({
        "config.rateLimiting.chat": "120 PER Minute",
        "config.rateLimiting.embedding": "10/second; 500 per 2 hours",
        "config.rateLimiting.audio": "5 per hour|20 per day",
    }) == {"chat": "120 PER Minute", "embedding": "10/second; 500 per 2 hours", "audio": "5 per hour|20 per day"}


def test_legacy_limit_renders_as_chat():
    """A 2.5.0 values file that only sets `limit` keeps working on upgrade."""
    assert _rate_limiting({"config.rateLimiting.limit": "45 per minute"}) == {"chat": "45 per minute"}


def _pattern_error(key):
    """The schema's pattern error for `key`, as helm 3 and helm 4 word it.

    helm 3: `config.rateLimiting.chat: Does not match pattern '...'`;
    helm 4: `at '/config/rateLimiting/chat': '...' does not match pattern '...'`.
    """
    return rf"(config\.rateLimiting\.{key}\b|/config/rateLimiting/{key}').*does not match pattern"


@pytest.mark.parametrize("extra, message", [
    ({"config.rateLimiting.chat": "120 per minute", "config.rateLimiting.limit": "45 per minute"}, "not both"),
    ({"config.rateLimiting.embeddings": "500 per minute"}, "embeddings"),
    ({"config.rateLimiting.audio": "20"}, "audio"),
    ({"config.rateLimiting.chat": "30 per minuet"}, _pattern_error("chat")),
    ({"config.rateLimiting.limit": "45 per mintue"}, _pattern_error("limit")),
    ({"config.rateLimiting.embedding": "500 a minute"}, _pattern_error("embedding")),
    ({"config.rateLimiting.audio": "20 per m"}, _pattern_error("audio")),
], ids=["chat-and-limit", "misspelled-key", "wrong-type", "malformed-chat", "malformed-limit",
        "malformed-embedding", "malformed-audio"])
def test_invalid_values_fail(extra, message):
    with pytest.raises(subprocess.CalledProcessError) as exc:
        _render(extra)
    assert re.search(message, exc.value.stderr, re.IGNORECASE | re.DOTALL), exc.value.stderr
