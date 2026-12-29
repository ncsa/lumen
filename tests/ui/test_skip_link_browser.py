"""The skip links on a desktop and two emulated phones, in a real browser (#802).

Every page starts <body> with Lumen's own Skip to main content link, and loads
SkipTo.js from its CDN with displayOption:onfocus. These tests open the landing
page (landing.html) and the logged-out Connect page (base.html) in three
Playwright contexts: desktop Chromium, devices["iPhone 13"] and
devices["Pixel 7"]. Same-origin requests go to the Flask test client; the
SkipTo request is answered with the pinned 5.11.3 copy in tests/fixtures/vendor
(the version the CDN served when this was written), and Bootstrap's CSS with
its pinned copy, so the tests need no network.

Emulated Chromium moves DOM focus with focus() and Tab; it cannot show what
VoiceOver or TalkBack do with their own cursor, so the real-phone check stays
manual.
"""
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.ui.test_key_tables import ORIGIN

VENDOR = Path(__file__).parent.parent / "fixtures" / "vendor"
# Must match the URL base.html and landing.html load.
SKIPTO_URL = "https://skipto-landmarks-headings.github.io/page-script-5/dist/skipto.min.js"
SKIPTO_JS = VENDOR / "skipto-5.11.3.min.js"
BOOTSTRAP_CSS_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/css/bootstrap.min.css"
BOOTSTRAP_CSS = VENDOR / "bootstrap-5.3.8.min.css"

# SkipTo 5.11.3's mobile check, copied from the fixture. With
# displayOption:popup and a matching user agent plus touch, SkipTo hides its
# button and adds an off-screen <a href="#">; onfocus skips that branch.
SKIPTO_MOBILE_UA = re.compile(r"(iPad|iPhone|iPod|android)")

PAGES = ["/", "/connect"]  # landing.html, base.html
CONTEXTS = ["desktop", "iPhone 13", "Pixel 7"]


def _luminance(rgb):
    def channel(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(fg, bg):
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _rgb(css):
    parts = re.findall(r"[\d.]+", css)
    assert len(parts) == 3 or (len(parts) == 4 and float(parts[3]) == 1), f"not an opaque colour: {css}"
    return tuple(float(p) for p in parts[:3])


@pytest.fixture
def open_page(client, browser, playwright):
    """Return open(kind, path) -> (page, uncaught errors) in a fresh browser context."""
    def handle(route, request):
        url = urlsplit(request.url)
        if request.url == SKIPTO_URL:
            route.fulfill(status=200, content_type="application/javascript", body=SKIPTO_JS.read_bytes())
            return
        if request.url == BOOTSTRAP_CSS_URL:
            route.fulfill(status=200, content_type="text/css",
                          headers={"Access-Control-Allow-Origin": "*"}, body=BOOTSTRAP_CSS.read_bytes())
            return
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()  # other CDN assets: keep the test hermetic
            return
        with client.get(url.path + (f"?{url.query}" if url.query else "")) as resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

    contexts = []

    def _open(kind, path):
        options = {}
        if kind != "desktop":
            options = dict(playwright.devices[kind])
            options.pop("default_browser_type")  # the descriptor's own engine; we run Chromium
        context = browser.new_context(**options)
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(10_000)
        errors = []
        page.on("pageerror", errors.append)
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}{path}")
        # SkipTo has built its button in its shadow root.
        page.wait_for_function(
            "() => document.querySelector('skip-to-content')?.shadowRoot?.querySelector('.menu-button button')")
        return page, errors

    yield _open
    for context in contexts:
        context.close()


def _box(page, selector):
    return page.eval_on_selector(selector, """el => {
        const r = el.getBoundingClientRect();
        return {x: r.x, y: r.y, width: r.width, height: r.height};
    }""")


def _viewport(page):
    return page.evaluate("() => ({width: window.innerWidth, height: window.innerHeight})")


def _inside(box, viewport):
    return (box["width"] > 1 and box["height"] > 1 and box["x"] >= 0 and box["y"] >= 0
            and box["x"] + box["width"] <= viewport["width"]
            and box["y"] + box["height"] <= viewport["height"])


SKIPTO_BUTTON_BOX = """() => {
    const r = document.querySelector('skip-to-content').shadowRoot
        .querySelector('.menu-button button').getBoundingClientRect();
    return {x: r.x, y: r.y, width: r.width, height: r.height};
}"""


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize("kind", CONTEXTS)
def test_skip_link_is_visible_on_focus_and_moves_to_main(open_page, kind, path):
    page, errors = open_page(kind, path)
    viewport = _viewport(page)

    # Before focus: a clipped 1px box at the top-left, not moved off-screen.
    before = _box(page, ".skip-link")
    assert before["width"] == 1 and before["height"] == 1, before
    assert abs(before["x"]) <= 1 and abs(before["y"]) <= 1, before
    assert page.eval_on_selector(".skip-link", "el => getComputedStyle(el).clip") == "rect(0px, 0px, 0px, 0px)"

    page.focus(".skip-link")
    box = _box(page, ".skip-link")
    assert _inside(box, viewport), (box, viewport)
    # Nothing covers it.
    assert page.evaluate("""([x, y]) => document.elementFromPoint(x, y)
        === document.querySelector('.skip-link')""",
        [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
    colors = page.eval_on_selector(".skip-link", """el => {
        const s = getComputedStyle(el);
        return [s.color, s.backgroundColor];
    }""")
    assert _contrast(_rgb(colors[0]), _rgb(colors[1])) >= 4.5, colors

    page.keyboard.press("Enter")
    assert page.evaluate("() => document.activeElement.id") == "main-content"
    assert errors == []


@pytest.mark.parametrize("path", PAGES)
def test_tab_reaches_skip_link_on_desktop(open_page, path):
    """SkipTo's button comes first in the tab order, then Lumen's link."""
    page, _ = open_page("desktop", path)
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement.tagName") == "SKIP-TO-CONTENT"
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement.className") == "skip-link"
    assert _inside(_box(page, ".skip-link"), _viewport(page))


@pytest.mark.parametrize("path", PAGES)
def test_skipto_on_iphone_keeps_its_button(open_page, path):
    page, errors = open_page("iPhone 13", path)
    # The context must take SkipTo's mobile branch, or this test proves nothing.
    assert SKIPTO_MOBILE_UA.search(page.evaluate("() => navigator.userAgent"))
    assert page.evaluate("() => navigator.maxTouchPoints") > 0

    # With popup, SkipTo would have added an off-screen <a href="#"> here.
    assert page.query_selector('body > a[href="#"]') is None

    page.evaluate("() => document.querySelector('skip-to-content').shadowRoot"
                  ".querySelector('.menu-button button').focus()")
    viewport = _viewport(page)
    page.wait_for_function(f"() => {{ const b = ({SKIPTO_BUTTON_BOX})(); "
                           f"return b.width > 1 && b.y >= 0 && b.y + b.height <= {viewport['height']}; }}")
    assert _inside(page.evaluate(SKIPTO_BUTTON_BOX), viewport)
    assert errors == []


# Pixel 7 gets no SkipTo test: SkipTo's mobile regex is case-sensitive and
# does not match Pixel 7's "Android" user agent, so SkipTo already ran its
# desktop popup path there before #802. On Android the fix is the native link,
# which test_skip_link_is_visible_on_focus_and_moves_to_main covers.


@pytest.mark.parametrize("path", PAGES)
def test_skipto_on_desktop_stays_hidden_until_focused(open_page, path):
    """1.25.0 behaviour: SkipTo's button is above the viewport until it has focus."""
    page, errors = open_page("desktop", path)
    before = page.evaluate(SKIPTO_BUTTON_BOX)
    assert before["y"] + before["height"] <= 0, before

    page.keyboard.press("Tab")
    viewport = _viewport(page)
    page.wait_for_function(f"() => {{ const b = ({SKIPTO_BUTTON_BOX})(); "
                           f"return b.y >= 0 && b.y + b.height <= {viewport['height']}; }}")
    assert _inside(page.evaluate(SKIPTO_BUTTON_BOX), viewport)
    assert errors == []
