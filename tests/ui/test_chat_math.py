"""Math in chat replies renders with KaTeX, in stored and live replies.

/chat is served through the open_chat fixture (conftest.py), which loads the
pinned marked, DOMPurify and KaTeX copies from tests/fixtures/vendor. The
browser checks each copy against the integrity hash in chat.html, so a copy
that drifts from the pin fails here. Every test also asserts there was no
uncaught page error.
"""
import re
from datetime import datetime

import pytest

from lumen.extensions import db
from lumen.models.conversation import Conversation
from lumen.models.message import Message
from tests.ui.conftest import _sse
from tests.ui.test_chat_copy import _open_stored, _send

BUBBLE = ".chat-bubble-assistant"
TWO_PARAGRAPHS = "$x^2$\n\n$$\\int_0^1 x\\,dx$$"
LEFTOVER = re.compile(r"(?:MATH|CODE)[0-9a-f]+X\d+X")
ATTR_TITLE = "$a$<img src=x onerror=window.__pwned=1>"
ATTR_PAYLOAD = f'<a title="{ATTR_TITLE}">x</a>'
LINK_TITLE_PAYLOAD = f'[x](https://e.example "{ATTR_TITLE}")'


@pytest.fixture
def stored_reply(app, test_user):
    """Return save(content) -> conversation uuid with one user message and that assistant reply."""
    def _save(content):
        with app.app_context():
            conv = Conversation(entity_id=test_user["id"], title="Math", model="test-model")
            db.session.add(conv)
            db.session.flush()
            db.session.add_all([
                Message(conversation_id=conv.id, role="user", content="Some math please",
                        created_at=datetime(2026, 1, 2, 3, 4, 5)),
                Message(conversation_id=conv.id, role="assistant", content=content, input_tokens=1,
                        output_tokens=1, created_at=datetime(2026, 1, 2, 3, 4, 6)),
            ])
            db.session.commit()
            return str(conv.uuid)
    return _save


@pytest.fixture
def chat(open_chat):
    """Return open(stream=None) -> page, recording uncaught page errors in open.errors."""
    errors = []

    def _open(stream=None):
        page = open_chat(stream=stream)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        return page

    _open.errors = errors
    return _open


def _show_stored(chat, stored_reply, content):
    cid = stored_reply(content)  # before the page loads, so the sidebar lists it
    page = chat()
    _open_stored(page, cid)
    return page


def test_inline_math_renders(chat, stored_reply):
    page = _show_stored(chat, stored_reply, "Area is $x^2$ here.")

    assert page.locator(f"{BUBBLE} .katex").count() == 1
    assert page.locator(f"{BUBBLE} .katex-display").count() == 0
    assert "$" not in page.inner_text(BUBBLE)
    assert chat.errors == []


def test_display_math_renders(chat, stored_reply):
    page = _show_stored(chat, stored_reply, "$$\\int_0^1 x\\,dx$$")

    assert page.locator(f"{BUBBLE} .katex-display").count() == 1
    assert page.locator(f"{BUBBLE} .katex").count() == 1
    assert chat.errors == []


def test_math_in_a_code_span_stays_code(chat, stored_reply):
    page = _show_stored(chat, stored_reply, "Write `$x$` literally.")

    code = page.locator(f"{BUBBLE} code")
    assert code.count() == 1
    assert code.inner_text() == "$x$"
    assert page.locator(f"{BUBBLE} .katex").count() == 0
    assert chat.errors == []


@pytest.mark.parametrize("content", [
    TWO_PARAGRAPHS,           # separate paragraphs
    "$a$ and **$b$**",        # separate text nodes in one paragraph
    "$a$ and $b$",            # one text node
], ids=["two-paragraphs", "plain-and-bold", "same-text-node"])
def test_every_math_region_renders(chat, stored_reply, content):
    page = _show_stored(chat, stored_reply, content)

    assert page.locator(f"{BUBBLE} .katex").count() == 2
    assert "%%" not in page.inner_text(BUBBLE)
    assert not LEFTOVER.search(page.text_content(BUBBLE))
    assert chat.errors == []


@pytest.mark.parametrize("with_done", [True, False], ids=["done", "no-done"])
def test_live_reply_renders_every_math_region(chat, with_done):
    first, second = TWO_PARAGRAPHS.split("\n\n")
    events = [{"chunk": first + "\n\n"}, {"chunk": second}]
    if with_done:
        events.append({"done": True, "reply": TWO_PARAGRAPHS, "input_tokens": 1, "output_tokens": 2})
    page = chat(stream=(200, "text/event-stream", _sse(*events)))
    _send(page)

    assert page.locator(f"{BUBBLE} .katex").count() == 2
    assert page.locator(f"{BUBBLE} .katex-display").count() == 1
    assert "%%" not in page.inner_text(BUBBLE)
    assert not LEFTOVER.search(page.text_content(BUBBLE))
    assert chat.errors == []


def _assert_not_injected(page, chat):
    assert page.evaluate("typeof window.__pwned") == "undefined"
    assert page.locator(f"{BUBBLE} img").count() == 0
    assert page.locator(f"{BUBBLE} [onerror]").count() == 0
    assert chat.errors == []


def test_math_in_a_raw_html_attribute_is_not_injected(chat, stored_reply):
    page = _show_stored(chat, stored_reply, ATTR_PAYLOAD)

    assert page.get_attribute(f"{BUBBLE} a", "title") == ATTR_TITLE
    _assert_not_injected(page, chat)


def test_math_nested_in_a_later_region_keeps_its_source_in_an_attribute(chat, stored_reply):
    # The $...$ pass captures the already extracted \(x\) region.
    title = "Price $5 (\\(x\\))–$10"
    page = _show_stored(chat, stored_reply, f'<a title="{title}">x</a>')

    assert page.get_attribute(f"{BUBBLE} a", "title") == title
    assert chat.errors == []


def test_math_nested_in_a_later_region_renders_once_in_text(chat, stored_reply):
    # The $...$ pass would capture the already extracted \(x\) region; it stays text.
    page = _show_stored(chat, stored_reply, "Price $5 (\\(x\\))–$10")

    text = page.text_content(BUBBLE)
    assert not LEFTOVER.search(text)
    assert page.locator(f"{BUBBLE} .katex").count() == 1
    assert page.inner_text(BUBBLE).startswith("Price $5 (")
    assert ")–$10" in text
    assert chat.errors == []


def test_code_span_inside_math_stays_code(chat, stored_reply):
    page = _show_stored(chat, stored_reply, "$\\text{use `a`}$")

    assert not LEFTOVER.search(page.text_content(BUBBLE))
    assert page.locator(f"{BUBBLE} .katex").count() == 0
    assert page.inner_text(f"{BUBBLE} code") == "a"
    assert page.inner_text(BUBBLE).startswith("$\\text{use a}$")
    assert chat.errors == []


def test_math_in_a_markdown_link_title_is_not_injected(chat, stored_reply):
    page = _show_stored(chat, stored_reply, LINK_TITLE_PAYLOAD)

    assert page.locator(f"{BUBBLE} a").count() == 1
    assert page.get_attribute(f"{BUBBLE} a", "title") == ATTR_TITLE
    assert page.locator(f"{BUBBLE} .katex").count() == 0
    _assert_not_injected(page, chat)


@pytest.mark.parametrize("forged", ["%%MATH_999%%", "%%MATH_0%%", "%%CODE_3%%"])
def test_forged_placeholder_renders_as_text(chat, stored_reply, forged):
    page = _show_stored(chat, stored_reply, f"Before {forged} after")

    assert page.inner_text(BUBBLE).startswith(f"Before {forged} after")
    assert page.locator(f"{BUBBLE} .katex").count() == 0
    assert chat.errors == []


@pytest.mark.parametrize("with_done", [True, False], ids=["done", "no-done"])
def test_live_reply_with_math_in_an_attribute_is_not_injected(chat, with_done):
    half = len(ATTR_PAYLOAD) // 2
    events = [{"chunk": ATTR_PAYLOAD[:half]}, {"chunk": ATTR_PAYLOAD[half:]}]
    if with_done:
        events.append({"done": True, "reply": ATTR_PAYLOAD, "input_tokens": 1, "output_tokens": 2})
    page = chat(stream=(200, "text/event-stream", _sse(*events)))
    _send(page)

    assert page.get_attribute(f"{BUBBLE} a", "title") == ATTR_TITLE
    _assert_not_injected(page, chat)
