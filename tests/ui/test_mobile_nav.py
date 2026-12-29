"""Collapsible header menu of the UIC and UIS themes on phones and narrow windows (#916).

Below 1200px the header links go behind a menu button; from 1200px up they show
inline as before. Pages are served hermetically: same-origin requests go to the
Flask test client and Bootstrap comes from the pinned copy.
"""
from urllib.parse import urlsplit

import pytest

from tests.routes.test_theme_favicon import _theme
from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN
from tests.ui.test_models_filter_browser import BOOTSTRAP_CSS, BOOTSTRAP_CSS_URL

THEMES = ["uic", "uis"]

PHONE = {"width": 375, "height": 667}
SMALL_PHONE = {"width": 320, "height": 568}
TABLET = {"width": 768, "height": 1024}
DESKTOP = {"width": 1280, "height": 800}

REGULAR = ["Chat", "Profile", "Groups", "Models", "Usage", "Help", "Log Out"]
ADMIN = ["Chat", "Profile", "Projects", "Groups", "Models", "Usage", "Users", "Config", "Audit log",
         "Help", "Log Out"]
APP_NAME = object()  # stands for the configured app name

# (client fixture, path, links expected in the panel)
CASES = {
    "chat": ("auth_client", "/chat", REGULAR),
    "profile": ("auth_client", "/profile", REGULAR),
    "admin": ("admin_client", "/profile", ADMIN),
    "anonymous": ("client", "/", [APP_NAME, "Help", "Login"]),
    "hide_nav": ("auth_client", "/device", [APP_NAME, "Help", "Log Out"]),
}

VENDOR = {
    BOOTSTRAP_CSS_URL: ("text/css", BOOTSTRAP_CSS),
    BOOTSTRAP_JS_URL: ("application/javascript", BOOTSTRAP_JS),
}


@pytest.fixture(params=THEMES)
def theme(request, app):
    with _theme(app, request.param):
        yield request.param


@pytest.fixture
def open_page(request, browser, theme):
    """Return a function opening *case* at *viewport* -> page."""
    pages = []

    def open_(case, viewport):
        fixture, path, _ = CASES[case]
        client = request.getfixturevalue(fixture)

        def handle(route, req):
            if req.url in VENDOR:
                content_type, body = VENDOR[req.url]
                route.fulfill(status=200, content_type=content_type,
                              headers={"Access-Control-Allow-Origin": "*"}, body=body.read_bytes())
                return
            url = urlsplit(req.url)
            if f"{url.scheme}://{url.netloc}" != ORIGIN:
                route.abort()
                return
            with client.get(url.path + (f"?{url.query}" if url.query else "")) as resp:
                route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

        page = browser.new_page(viewport=viewport)
        pages.append(page)
        page.set_default_timeout(10_000)
        errors = []
        page.on("pageerror", errors.append)
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}{path}")
        page.wait_for_load_state("load")
        page.errors = errors
        return page

    yield open_
    for page in pages:
        page.close()


def _expected(app, case):
    return [app.config["APP_NAME"] if link is APP_NAME else link for link in CASES[case][2]]


def _toggle(theme):
    return f".{theme}-menu-toggle"


def _visible_links(page, theme):
    return page.eval_on_selector_all(
        f"#{theme}Nav a", "links => links.filter(a => a.checkVisibility()).map(a => a.textContent.trim())")


def _click_toggle(page, theme):
    page.click(_toggle(theme))
    page.wait_for_function("!document.querySelector('.collapsing')")


def _box(page, selector):
    return page.eval_on_selector(selector, """el => {
        const r = el.getBoundingClientRect();
        return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
    }""")


# Each link is visible, inside the viewport, and the top element at its centre.
_UNCOVERED = """links => links.filter(a => a.checkVisibility()).map(a => {
    const r = a.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const top = document.elementFromPoint(x, y);
    return {
        text: a.textContent.trim(),
        inViewport: r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight,
        onTop: !!top && a.contains(top),
        height: r.height,
    };
})"""


@pytest.mark.parametrize("case", sorted(CASES))
def test_phone_menu_opens_and_closes(app, open_page, theme, case):
    page = open_page(case, PHONE)
    toggle = _toggle(theme)
    assert page.is_visible(toggle)
    assert _visible_links(page, theme) == []
    assert page.get_attribute(toggle, "aria-controls") == f"{theme}Nav"
    assert page.get_attribute(toggle, "aria-expanded") == "false"

    _click_toggle(page, theme)
    assert page.get_attribute(toggle, "aria-expanded") == "true"
    assert _visible_links(page, theme) == _expected(app, case)
    for link in page.eval_on_selector_all(f"#{theme}Nav a", _UNCOVERED):
        assert link["inViewport"], link
        assert link["onTop"], link
        assert link["height"] >= 44, link

    _click_toggle(page, theme)
    assert page.get_attribute(toggle, "aria-expanded") == "false"
    assert _visible_links(page, theme) == []
    assert page.errors == []


@pytest.mark.parametrize("case", sorted(CASES))
def test_toggle_icon_is_inline_svg(open_page, theme, case):
    page = open_page(case, PHONE)
    icon = page.eval_on_selector(f"{_toggle(theme)} svg", """svg => {
        const r = svg.getBoundingClientRect();
        return {width: r.width, height: r.height, cls: svg.getAttribute('class') || ''};
    }""")
    assert icon["width"] > 0 and icon["height"] > 0
    assert "bi-" not in icon["cls"]
    assert page.eval_on_selector_all(f"{_toggle(theme)} [class*='bi-']", "els => els.length") == 0


def test_label_hidden_on_phone_visible_on_tablet(open_page, theme):
    page = open_page("profile", PHONE)
    label = f".{theme}-menu-label"
    assert _box(page, label)["width"] <= 1
    assert page.get_by_role("button", name="Menu", exact=True).count() == 1

    page.set_viewport_size(TABLET)
    box = _box(page, label)
    assert box["width"] > 1 and box["height"] > 1
    assert page.is_visible(label)


@pytest.mark.parametrize("viewport", [PHONE, SMALL_PHONE], ids=["375", "320"])
@pytest.mark.parametrize("case", ["anonymous", "profile", "admin"])
def test_no_sideways_overflow_on_phones(open_page, theme, case, viewport):
    page = open_page(case, viewport)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    toggle = _box(page, _toggle(theme))
    assert toggle["left"] >= 0 and toggle["right"] <= viewport["width"]
    assert toggle["top"] >= 0 and toggle["bottom"] <= viewport["height"]
    logo = _box(page, f".{theme}-logo")
    assert logo["top"] < toggle["bottom"] and toggle["top"] < logo["bottom"]


@pytest.mark.parametrize("theme", ["uic"], indirect=True)
def test_uic_footer_keeps_its_padding_on_phones(open_page, theme):
    page = open_page("profile", PHONE)
    padding = page.eval_on_selector(
        "footer .uic-container", "el => [getComputedStyle(el).paddingLeft, getComputedStyle(el).paddingRight]")
    assert padding == ["24px", "24px"]


def test_open_menu_does_not_move_chat_input(open_page, theme):
    page = open_page("chat", PHONE)
    before = _box(page, ".chat-input-bar")
    _click_toggle(page, theme)
    assert _visible_links(page, theme) == REGULAR
    assert _box(page, ".chat-input-bar") == before


@pytest.mark.parametrize("case", ["profile", "admin"])
def test_desktop_shows_links_inline(app, open_page, theme, case):
    page = open_page(case, DESKTOP)
    assert not page.is_visible(_toggle(theme))
    assert _visible_links(page, theme) == _expected(app, case)
    nav = _box(page, f"#{theme}Nav")
    header = _box(page, "header")
    assert header["height"] >= 80
    assert nav["bottom"] <= header["bottom"]
    assert page.errors == []


# Best contrast of the focused element's focus cues (its outline, plus the left border
# when withBorder) against the background behind it (WCAG 2.1 1.4.11 asks for 3:1).
_FOCUS_CONTRAST = """([el, withBorder]) => {
    const rgb = c => (c.match(/[\\d.]+/g) || []).slice(0, 4).map(Number);
    const lum = ([r, g, b]) => {
        const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
    let bgEl = el.parentElement, bg;
    while (bgEl) {
        bg = rgb(getComputedStyle(bgEl).backgroundColor);
        if (bg.length === 3 || bg[3] > 0) break;
        bgEl = bgEl.parentElement;
    }
    const s = getComputedStyle(el);
    const cues = [];
    if (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) >= 2) cues.push(s.outlineColor);
    if (withBorder && s.borderLeftStyle !== 'none' && parseFloat(s.borderLeftWidth) >= 2) cues.push(s.borderLeftColor);
    const opaque = cues.map(rgb).filter(c => c.length === 3 || c[3] > 0);
    return {focusVisible: el.matches(':focus-visible'), best: Math.max(0, ...opaque.map(c => ratio(c, bg)))};
}"""


def test_keyboard_focus_cues_have_3_to_1_contrast(open_page, theme):
    page = open_page("profile", PHONE)
    toggle = _toggle(theme)
    page.focus(toggle)
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    result = page.evaluate(_FOCUS_CONTRAST, [page.query_selector(toggle), False])
    assert result["focusVisible"]
    assert result["best"] >= 3, result

    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('.collapse.show') && !document.querySelector('.collapsing')")
    page.keyboard.press("Tab")
    link = f"#{theme}Nav a"
    assert page.eval_on_selector(link, "a => a === document.activeElement")
    page.wait_for_timeout(300)  # let the border-colour transition finish
    result = page.evaluate(_FOCUS_CONTRAST, [page.query_selector(link), True])
    assert result["focusVisible"]
    assert result["best"] >= 3, result
