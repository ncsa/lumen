"""Every button shows a visible keyboard focus ring, with real Bootstrap loaded.

Bootstrap's ``.btn:focus-visible`` sets ``outline: 0`` and its own rings are
faint, so app.css draws one solid ``--lumen-primary`` outline on keyboard
focus (WCAG 2.4.7). These tests load pages in headless Chromium with every
same-origin request answered by a Flask test client, and serve the pinned
Bootstrap CSS and JS for their CDN URLs, so Bootstrap's own focus rules are in
play. Each assertion reads computed styles after the element got keyboard
focus: a Tab press, or ``focus()`` right after a key press, which is what makes
``:focus-visible`` match.
"""
from datetime import datetime
from urllib.parse import urlsplit

import pytest

from lumen.extensions import db, oauth
from lumen.models.conversation import Conversation
from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN
from tests.ui.test_models_dashboard import _add_model, _consent

BOOTSTRAP_CSS_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/css/bootstrap.min.css"
BOOTSTRAP_CSS = BOOTSTRAP_JS.parent / "bootstrap-5.3.8.min.css"
VENDORED = {
    BOOTSTRAP_CSS_URL: ("text/css", BOOTSTRAP_CSS),
    BOOTSTRAP_JS_URL: ("application/javascript", BOOTSTRAP_JS),
}

# The focus ring of the element focused last, and the page's --lumen-primary
# resolved to the same rgb() form the outline colour computes to.
RING_JS = """el => {
  const s = getComputedStyle(el);
  const probe = document.createElement('span');
  probe.style.color = 'var(--lumen-primary)';
  document.body.appendChild(probe);
  const primary = getComputedStyle(probe).color;
  probe.remove();
  return {style: s.outlineStyle, width: parseFloat(s.outlineWidth), color: s.outlineColor,
          shadow: s.boxShadow, primary, focused: document.activeElement === el};
}"""

WHITE_HALO = "rgb(255, 255, 255) 0px 0px 0px 2px"

# How far the painted ring (outline plus offset, or the halo) sticks out past
# the element on each side, against the padding box of the nearest ancestor
# that clips. A negative number means that side of the ring is cut off.
ROOM_JS = """el => {
  const s = getComputedStyle(el);
  const out = Math.max(parseFloat(s.outlineOffset) + parseFloat(s.outlineWidth), 0);
  const r = el.getBoundingClientRect();
  for (let a = el.parentElement; a; a = a.parentElement) {
    const as = getComputedStyle(a);
    if (as.overflowX === 'visible' && as.overflowY === 'visible') continue;
    const box = a.getBoundingClientRect();
    const left = box.left + a.clientLeft, top = box.top + a.clientTop;
    return {clip: a.tagName + '.' + a.className, top: r.top - out - top, left: r.left - out - left,
            right: left + a.clientWidth - (r.right + out), bottom: top + a.clientHeight - (r.bottom + out)};
  }
  return null;
}"""


def _opener(client, browser):
    """Return (open(path, ready) -> page, pages), answering requests with client."""
    pages = []

    def handle(route, request):
        if request.url in VENDORED:
            content_type, path = VENDORED[request.url]
            # Loaded with crossorigin + integrity, so they need CORS.
            route.fulfill(status=200, content_type=content_type,
                          headers={"Access-Control-Allow-Origin": "*"}, body=path.read_bytes())
            return
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()  # other CDN assets: keep the test hermetic
            return
        path = url.path + (f"?{url.query}" if url.query else "")
        resp = client.post(path, json=request.post_data_json) if request.method == "POST" else client.get(path)
        # Close the response: a static file stays open until it is.
        with resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type,
                          headers={k: v for k, v in resp.headers.items() if k.lower() == "location"},
                          body=resp.get_data())

    def _open(path, ready, width=1280):
        page = browser.new_page(viewport={"width": width, "height": 900})
        pages.append(page)
        page.set_default_timeout(10_000)
        page.route("**/*", handle)
        page.goto(f"{ORIGIN}{path}")
        page.wait_for_selector(ready, state="attached")
        # Bootstrap animates box-shadow; read the end state, not a frame of it.
        page.add_style_tag(content="*, *::before, *::after { transition: none !important; }")
        return page

    return _open, pages


@pytest.fixture
def open_as():
    """Return open(client, browser, path, ready) -> page; closes the pages afterwards."""
    all_pages = []

    def _open(client, browser, path, ready, width=1280):
        opener, pages = _opener(client, browser)
        all_pages.append(pages)
        return opener(path, ready, width)

    yield _open
    for pages in all_pages:
        for page in pages:
            page.close()


@pytest.fixture
def oauth_provider(monkeypatch):
    """Show **Login with OAuth2** on the landing page for this test only."""
    monkeypatch.setattr(oauth, "provider", object(), raising=False)


def _keyboard_focus(page, selector):
    """Focus the first match as a keyboard user would, and return its ring."""
    el = page.locator(selector).first
    page.keyboard.press("Shift")  # a key press makes the next focus() :focus-visible
    el.focus()
    return el.evaluate(RING_JS)


def _tab_to(page, selector, limit=60):
    """Press Tab until the first match has focus, and return its ring."""
    el = page.locator(selector).first
    for _ in range(limit):
        page.keyboard.press("Tab")
        if el.evaluate("el => document.activeElement === el"):
            return el.evaluate(RING_JS)
    raise AssertionError(f"Tab never reached {selector}")


def _assert_ring_fits(page, selector):
    """The keyboard ring of every match is painted whole, not cut by a scrolling ancestor."""
    count = page.locator(selector).count()
    assert count, f"no {selector} on the page"
    for i in range(count):
        el = page.locator(selector).nth(i)
        page.keyboard.press("Shift")
        el.focus()
        assert el.evaluate("el => el.matches(':focus-visible')"), f"{selector} #{i} has no keyboard focus"
        room = el.evaluate(ROOM_JS)
        assert room is None or min(room["top"], room["left"], room["right"], room["bottom"]) >= 0, (
            f"{selector} #{i}: ring clipped by {room}"
        )


def _assert_no_mouse_ring(el):
    ring = el.evaluate(RING_JS)
    assert ring["focused"], ring
    assert el.evaluate("el => el.matches(':focus-visible')") is False
    assert ring["style"] == "none", ring
    assert ring["shadow"] == "none", ring


def _assert_primary_ring(ring, what):
    assert ring["focused"], f"{what} did not get focus"
    assert ring["style"] == "solid", f"{what}: outline {ring}"
    assert ring["width"] >= 2, f"{what}: outline {ring}"
    assert ring["color"] == ring["primary"], f"{what}: outline {ring}"


def test_landing_login_buttons_show_primary_ring(oauth_provider, client, browser, open_as):
    # client only: auth_client signs the same client in, and / then redirects.
    page = open_as(client, browser, "/", "main")
    assert page.get_by_role("link", name="Login with OAuth2").count() == 1
    _assert_primary_ring(_tab_to(page, "a.btn-login"), "Login with OAuth2")
    _assert_primary_ring(_tab_to(page, "a.btn-outline-primary"), "Dev Login")


def test_mouse_click_on_login_shows_no_ring(oauth_provider, client, browser, open_as):
    page = open_as(client, browser, "/", "main")
    login = page.locator("a.btn-login")
    login.evaluate("el => el.addEventListener('click', e => e.preventDefault())")
    login.click()
    _assert_no_mouse_ring(login)


@pytest.fixture
def conversation(app, test_user):
    with app.app_context():
        db.session.add(Conversation(entity_id=test_user["id"], title="Focus me", model="test-model"))
        db.session.commit()


def test_chat_controls_show_primary_ring(conversation, auth_client, browser, open_as):
    page = open_as(auth_client, browser, "/chat", ".conv-remove-btn")
    _assert_primary_ring(_keyboard_focus(page, ".attach-btn"), ".attach-btn")
    _assert_primary_ring(_keyboard_focus(page, ".conv-remove-btn"), ".conv-remove-btn")


def test_profile_controls_show_primary_ring(app, test_user, auth_client, browser, open_as):
    acked = _add_model(app, "acked-model", True, needs_ack=True)
    _add_model(app, "pending-model", True, needs_ack=True)
    _consent(app, test_user["id"], acked, consented_at=datetime(2026, 1, 1))
    page = open_as(auth_client, browser, "/profile", "#model-tbody .ack-btn")
    _assert_primary_ring(_tab_to(page, "#tab-chat"), "profile tab")
    _assert_primary_ring(_keyboard_focus(page, "#tab-models"), "models tab")
    page.keyboard.press("Enter")
    _assert_primary_ring(_keyboard_focus(page, "#model-tbody .consent-info-btn"), ".consent-info-btn")
    _assert_primary_ring(_keyboard_focus(page, "#model-tbody .ack-btn"), ".ack-btn")


def test_admin_config_controls_show_primary_ring(admin_client, browser, open_as):
    page = open_as(admin_client, browser, "/admin/config", ".cfg-nav-btn")
    _assert_primary_ring(_keyboard_focus(page, ".cfg-nav-btn"), ".cfg-nav-btn")
    _assert_ring_fits(page, ".cfg-nav-btn")
    page.evaluate("bootstrap.Modal.getOrCreateInstance(document.getElementById('removed-fields-modal')).show()")
    page.wait_for_selector("#removed-fields-modal.show .btn-close", state="visible")
    _assert_primary_ring(_keyboard_focus(page, "#removed-fields-modal .btn-close"), "modal .btn-close")


def test_modal_close_pressed_with_mouse_shows_no_ring(admin_client, browser, open_as):
    page = open_as(admin_client, browser, "/admin/config", ".cfg-nav-btn")
    page.evaluate("bootstrap.Modal.getOrCreateInstance(document.getElementById('removed-fields-modal')).show()")
    close = page.locator("#removed-fields-modal .btn-close")
    close.wait_for(state="visible")
    box = close.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()  # pressed and held: focused, not yet dismissed
    _assert_no_mouse_ring(close)
    page.mouse.up()


def test_menu_toggle_clicked_shows_no_ring(auth_client, browser, open_as):
    page = open_as(auth_client, browser, "/chat", "#chat-input", width=375)
    toggler = page.locator(".navbar-toggler")
    toggler.click()
    _assert_no_mouse_ring(toggler)


def test_admin_profile_buttons_ring_is_not_clipped(admin_client, test_user, browser, open_as):
    page = open_as(admin_client, browser, f"/admin/users/{test_user['uuid']}/profile", "#model-tbody", width=1280)
    _assert_ring_fits(page, "#main-content .mb-4 .btn")
    page = open_as(admin_client, browser, "/profile", "#model-tbody", width=1280)
    _assert_ring_fits(page, "#main-content .mb-4 .btn")


def test_model_sort_button_keeps_its_own_ring(auth_client, test_model, browser, open_as):
    page = open_as(auth_client, browser, "/models", ".model-sort-btn")
    ring = _keyboard_focus(page, ".model-sort-btn")
    _assert_primary_ring(ring, ".model-sort-btn")
    assert ring["width"] == 3
    # Bootstrap's .btn-link computes its own faint shadow here, so only rule out the halo.
    assert WHITE_HALO not in ring["shadow"], ring


def test_shared_ring_has_white_halo(auth_client, browser, open_as):
    page = open_as(auth_client, browser, "/models", ".model-sort-btn")
    ring = _keyboard_focus(page, ".model-row-toggle, #main-content .btn:not(.model-sort-btn)")
    assert ring["shadow"] == WHITE_HALO, ring


def _assert_white_ring(ring, what):
    assert ring["focused"], f"{what} did not get focus"
    assert ring["style"] == "solid", f"{what}: outline {ring}"
    assert ring["width"] >= 2, f"{what}: outline {ring}"
    assert ring["color"] == "rgb(255, 255, 255)", f"{what}: outline {ring}"


def test_header_links_show_white_ring(auth_client, browser, open_as):
    page = open_as(auth_client, browser, "/chat", "#chat-input")
    nav = page.locator("nav.navbar-dark")
    reached = []
    for _ in range(40):
        page.keyboard.press("Tab")
        if not nav.evaluate("nav => nav.contains(document.activeElement)"):
            if reached:
                break  # Tab has left the header
            continue
        el = page.locator(":focus")
        reached.append(el.evaluate("el => el.textContent.trim()"))
        _assert_white_ring(el.evaluate(RING_JS), reached[-1])
    assert reached[0] == page.locator(".navbar-brand").inner_text().strip(), reached
    assert reached[-1] == "Log Out", reached
    assert len(reached) == 1 + page.locator("nav .nav-link").count(), reached


def test_header_menu_toggle_shows_white_ring(auth_client, browser, open_as):
    page = open_as(auth_client, browser, "/chat", "#chat-input", width=375)
    assert page.locator(".navbar-toggler").is_visible()
    _assert_white_ring(_tab_to(page, ".navbar-toggler"), ".navbar-toggler")
