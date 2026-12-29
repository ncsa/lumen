"""Shared fixtures for the browser-driven UI tests.

`browser` is Playwright's Chromium (`uv run python -m playwright install chromium`)
or, failing that, the system Google Chrome. Outside CI the tests that use it
skip when neither starts; in CI (the CI env var is set) they fail instead.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN


@pytest.fixture(scope="module")
def playwright():
    """The running Playwright instance; its .devices holds the phone descriptors."""
    with sync_playwright() as pw:
        yield pw


@pytest.fixture(scope="module")
def browser(playwright):
    errors = []
    # Playwright's own Chromium if installed, else the system Google Chrome
    # (preinstalled on GitHub's Ubuntu runners).
    for channel in (None, "chrome"):
        try:
            b = playwright.chromium.launch(channel=channel)
            break
        except PlaywrightError as e:
            errors.append(str(e).splitlines()[0])
    else:
        if os.environ.get("CI"):
            pytest.fail(f"No browser could start: {errors}")
        pytest.skip(f"No browser could start: {errors}")
    yield b
    b.close()


# ── /chat in a browser (test_chat_copy.py, test_chat_math.py) ──

VENDOR = Path(__file__).parent.parent / "fixtures" / "vendor"
# Must match the scripts chat.html loads; each copy is that file, byte for byte.
VENDOR_JS = {
    "https://cdn.jsdelivr.net/npm/marked@18.1.2/lib/marked.umd.js": VENDOR / "marked-18.1.2.umd.js",
    "https://cdn.jsdelivr.net/npm/dompurify@3.4.17/dist/purify.min.js": VENDOR / "dompurify-3.4.17.purify.min.js",
    "https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.19.1/katex.min.js": VENDOR / "katex-0.19.1.katex.min.js",
    BOOTSTRAP_JS_URL: BOOTSTRAP_JS,
}

CLIPBOARD_STUB = """
window.__copied = [];
window.__clipboardFails = false;
Object.defineProperty(navigator, "clipboard", {
  configurable: true,
  value: {
    writeText(text) {
      if (window.__clipboardFails) return Promise.reject(new Error("denied"));
      window.__copied.push(text);
      return Promise.resolve();
    },
  },
});
"""


def _sse(*events):
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


@pytest.fixture
def open_chat(auth_client, browser):
    """Return open(stream=None) -> page; stream is (status, content_type, body) for /chat/stream.

    The JSON bodies posted to /chat/stream are collected in open.stream_bodies.
    """
    pages = []
    stream_bodies = []

    def _open(stream=None):
        def handle(route, request):
            url = urlsplit(request.url)
            if request.url in VENDOR_JS:
                # Loaded with crossorigin + integrity, so they need CORS.
                route.fulfill(status=200, content_type="application/javascript",
                              headers={"Access-Control-Allow-Origin": "*"}, body=VENDOR_JS[request.url].read_bytes())
                return
            if f"{url.scheme}://{url.netloc}" != ORIGIN:
                route.abort()
                return
            if url.path == "/chat/stream":
                stream_bodies.append(request.post_data_json)
                status, content_type, body = stream
                route.fulfill(status=status, content_type=content_type, body=body)
                return
            path = url.path + (f"?{url.query}" if url.query else "")
            if request.method == "DELETE":
                resp = auth_client.delete(path)
            elif request.method == "POST":
                resp = auth_client.post(path, json=request.post_data_json)
            else:
                resp = auth_client.get(path)
            # Close the response: a static file stays open until it is.
            with resp:
                route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

        page = browser.new_page()
        pages.append(page)
        page.set_default_timeout(10_000)
        page.add_init_script(CLIPBOARD_STUB)
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}/chat")
        page.wait_for_selector("#quick-chat-notice")
        return page

    _open.stream_bodies = stream_bodies
    yield _open
    for page in pages:
        page.close()
