"""Keep the chat input on screen when the page is zoomed or shows a banner.

Windows at 150% scaling leaves about 1280x600 CSS px for the page; a phone
with its keyboard open leaves even less. The full-height pages (chat, Help,
the config editor) must still show the chat input bar and Send button, with
the announcement banner shown or dismissed. Desktop windows shorter than 30rem
(853x400 is 150% zoom on top of 150% scaling, 640x300 is 200%) cannot fit the
header, banner and page on one screen: the page scrolls, and the page's panel
is one screen tall.

Pages are served by the Flask test client through page.route, like
test_chat_copy.py. Bootstrap's CSS is served from the pinned copy, because the
layout is built from its flex utilities.
"""
from urllib.parse import urlsplit

import pytest

from tests.ui.test_chat_copy import VENDOR_JS
from tests.ui.test_key_tables import ORIGIN
from tests.ui.test_models_filter_browser import BOOTSTRAP_CSS, BOOTSTRAP_CSS_URL

ANNOUNCEMENT = "Lumen will be down for scheduled maintenance on Saturday from 8 to 10 pm."

# Fully inside the viewport, horizontally and vertically.
IN_VIEW = """sel => {
  const r = document.querySelector(sel).getBoundingClientRect();
  return r.width > 0 && r.height > 0 && r.top >= 0 && r.left >= 0
    && r.bottom <= innerHeight && r.right <= innerWidth;
}"""
DOCUMENT_SCROLLS = "document.documentElement.scrollHeight > document.documentElement.clientHeight"
# Bootstrap turns on smooth scrolling; jump instead, so positions are final.
SCROLL_INTO_VIEW = "sel => document.querySelector(sel).scrollIntoView({behavior: 'instant'})"
SCROLL_TO_BOTTOM = "() => scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})"
PANEL_HEIGHT = "sel => document.querySelector(sel).getBoundingClientRect().height"
NO_HORIZONTAL_OVERFLOW = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
# The Illinois header (ilw-header from the toolkit CDN, which these tests do not
# load) is 131-135px tall on phones against the default navbar's 56px; the banner
# is the same height in both themes. Growing the navbar to that height gives the
# chat the space it has under the Illinois theme.
ILLINOIS_HEADER = "body > :has(> #main-content) > nav.navbar { min-height: 135px; }"
# The floating copy-all button must not cover any part of Send: the two boxes do
# not intersect and every point of Send hit-tests to Send.
SEND_UNCOVERED = """() => {
  const send = document.getElementById("send-btn").getBoundingClientRect();
  const copy = document.getElementById("copy-chat-btn").getBoundingClientRect();
  const apart = copy.right <= send.left || send.right <= copy.left
    || copy.bottom <= send.top || send.bottom <= copy.top;
  // A 4px grid over Send, kept 2px inside its fractional edges.
  for (let x = send.left + 2; x <= send.right - 2; x += 4) {
    for (let y = send.top + 2; y <= send.bottom - 2; y += 4) {
      const hit = document.elementFromPoint(x, y);
      if (!hit || !hit.closest("#send-btn")) return `${x},${y} hits ${hit && (hit.id || hit.className)}`;
    }
  }
  return apart || "copy-all intersects Send";
}"""


@pytest.fixture
def announcement(app, monkeypatch):
    monkeypatch.setitem(app.config, "APP_ANNOUNCEMENT", ANNOUNCEMENT)


@pytest.fixture
def open_page(browser):
    """Return open(client, path, width, height, mobile=False) -> page."""
    contexts = []

    def _open(client, path, width, height, mobile=False):
        def handle(route, request):
            url = urlsplit(request.url)
            if request.url == BOOTSTRAP_CSS_URL:
                route.fulfill(status=200, content_type="text/css",
                              headers={"Access-Control-Allow-Origin": "*"}, body=BOOTSTRAP_CSS.read_bytes())
                return
            if request.url in VENDOR_JS:
                route.fulfill(status=200, content_type="application/javascript",
                              headers={"Access-Control-Allow-Origin": "*"}, body=VENDOR_JS[request.url].read_bytes())
                return
            if f"{url.scheme}://{url.netloc}" != ORIGIN:
                route.abort()
                return
            with client.get(url.path + (f"?{url.query}" if url.query else "")) as resp:
                route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

        context = browser.new_context(viewport={"width": width, "height": height},
                                      is_mobile=mobile, has_touch=mobile)
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}{path}")
        return page

    yield _open
    for context in contexts:
        context.close()


@pytest.mark.parametrize("width, height", [(1280, 800), (1280, 600)])
@pytest.mark.parametrize("dismissed", [False, True], ids=["banner", "dismissed"])
def test_chat_input_fits_without_scrolling(auth_client, announcement, open_page, width, height, dismissed):
    page = open_page(auth_client, "/chat", width, height)
    if dismissed:
        page.click(".announcement-dismiss")
        assert not page.is_visible(".announcement-banner")
    else:
        assert page.is_visible(".announcement-banner")
    assert page.evaluate(IN_VIEW, "#chat-input")
    assert page.evaluate(IN_VIEW, "#send-btn")
    assert page.evaluate(SEND_UNCOVERED) is True
    assert page.evaluate("scrollY") == 0
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)


@pytest.mark.parametrize("width, height", [(667, 375), (375, 420)], ids=["landscape", "portrait-keyboard"])
@pytest.mark.parametrize("header", ["default", "illinois"])
def test_phone_input_bar_stays_in_view_while_typing(auth_client, announcement, open_page, width, height, header):
    """375x420 is a portrait phone with its keyboard open (the viewport resizes)."""
    page = open_page(auth_client, "/chat", width, height, mobile=True)
    if header == "illinois":
        page.add_style_tag(content=ILLINOIS_HEADER)
        assert page.evaluate("document.querySelector('nav.navbar').getBoundingClientRect().height") == 135
    assert page.is_visible(".announcement-banner")
    page.focus("#chat-input")
    assert page.evaluate(IN_VIEW, ".chat-input-bar")
    assert page.evaluate("scrollY") == 0
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)
    # Both actions stay reachable and apart; a tap at Send's top-right corner,
    # where the floating copy-all button would sit, reaches Send.
    assert page.evaluate(IN_VIEW, "#copy-chat-btn")
    assert page.evaluate(SEND_UNCOVERED) is True
    page.evaluate("""() => document.addEventListener("pointerdown",
      e => { window.__tapped = e.target.closest("button")?.id; }, {capture: true})""")
    box = page.locator("#send-btn").bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] - 4, box["y"] + 4)
    assert page.evaluate("window.__tapped") == "send-btn"


@pytest.mark.parametrize("client_name, path", [
    ("auth_client", "/chat"),
    ("auth_client", "/help/"),
    ("admin_client", "/admin/config"),
    ("auth_client", "/profile"),
])
@pytest.mark.parametrize("width, height", [(1280, 800), (375, 667)])
def test_banner_is_compact_on_full_height_pages(request, announcement, open_page, client_name, path, width, height):
    """Full-height pages use the phone-sized banner at every width; other pages
    keep the large banner from md up."""
    page = open_page(request.getfixturevalue(client_name), path, width, height)
    size = page.evaluate("parseFloat(getComputedStyle(document.querySelector('.announcement-banner')).fontSize)")
    full_height = path != "/profile"
    assert size == (16 if full_height or width < 768 else 24)
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)


@pytest.mark.parametrize("width, height", [(853, 400), (640, 300)])
def test_short_desktop_window_scrolls_to_the_chat_input(auth_client, announcement, open_page, width, height):
    page = open_page(auth_client, "/chat", width, height)
    assert page.evaluate(DOCUMENT_SCROLLS)
    page.evaluate(SCROLL_INTO_VIEW, "#send-btn")
    assert page.evaluate("scrollY") > 0
    assert page.evaluate(IN_VIEW, "#chat-input")
    assert page.evaluate(IN_VIEW, "#send-btn")
    assert page.evaluate(PANEL_HEIGHT, ".chat-page-layout") == pytest.approx(height, abs=1)
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)


def test_short_desktop_window_scrolls_help(auth_client, announcement, open_page):
    page = open_page(auth_client, "/help/", 640, 300)
    assert page.evaluate(DOCUMENT_SCROLLS)
    page.evaluate(SCROLL_TO_BOTTOM)
    assert page.evaluate("scrollY") > 0
    assert page.evaluate(PANEL_HEIGHT, ".help-page") == pytest.approx(300, abs=1)
    # The content keeps its own scroller: bring its last heading to the top of it.
    page.evaluate("""() => {
      const content = document.querySelector(".help-content");
      const headings = content.querySelectorAll("h1, h2, h3, h4, h5, h6");
      const last = headings[headings.length - 1];
      content.scrollTop += last.getBoundingClientRect().top - content.getBoundingClientRect().top;
      last.id = "last-help-heading";
    }""")
    assert page.evaluate("document.querySelector('.help-content').scrollTop") > 0
    assert page.evaluate(IN_VIEW, "#last-help-heading")
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)


@pytest.mark.parametrize("width, height", [(853, 400), (640, 300)])
def test_short_desktop_window_reaches_config_save(admin_client, announcement, open_page, width, height):
    page = open_page(admin_client, "/admin/config", width, height)
    assert page.evaluate(DOCUMENT_SCROLLS)
    page.evaluate(SCROLL_INTO_VIEW, "#btn-save")
    assert page.evaluate(IN_VIEW, "#btn-save")
    assert page.evaluate(PANEL_HEIGHT, ".cfg-layout") == pytest.approx(height, abs=1)
    assert page.evaluate(NO_HORIZONTAL_OVERFLOW)
