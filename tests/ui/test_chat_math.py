"""Math in chat replies renders with KaTeX, in stored and live replies.

/chat is served through the open_chat fixture (conftest.py), which loads the
pinned marked, DOMPurify and KaTeX copies from tests/fixtures/vendor. The
browser checks each copy against the integrity hash in chat.html, so a copy
that drifts from the pin fails here. Every test also asserts there was no
uncaught page error.
"""
from datetime import datetime

import pytest

from lumen.extensions import db
from lumen.models.conversation import Conversation
from lumen.models.message import Message
from tests.ui.conftest import _sse
from tests.ui.test_chat_copy import _open_stored, _send

BUBBLE = ".chat-bubble-assistant"
TWO_PARAGRAPHS = "$x^2$\n\n$$\\int_0^1 x\\,dx$$"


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
    assert chat.errors == []
