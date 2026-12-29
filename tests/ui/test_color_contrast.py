"""Text colour contrast (WCAG 2.2 SC 1.4.3) of rendered pages, in every theme.

Each case opens a page in headless Chromium, with every same-origin request
answered by the Flask test client, and runs axe-core's ``color-contrast`` rule
on it. axe computes the colours the browser really paints (alpha, layered
backgrounds, badges, rows rendered by JavaScript), so it is the source of
truth: a case fails on every ``violations`` node and on every ``incomplete``
node (a colour axe could not work out) that ``SKIPS`` does not explain. Text
made only of symbols (the ▲▼ sort arrows, a ✓ in a badge), which axe leaves
incomplete, is measured with axe's own colour functions and held to the same
ratio as other text. A dialog is checked on its own: the backdrop covers the
page behind it.

The stylesheets are served from pinned copies in tests/fixtures/vendor, so the
tests need no network: Bootstrap's CSS and JS, and for the illinois theme a
snapshot of the Illinois toolkit (``cdn.toolkit.illinois.edu/3/``, taken 2026-12-28): its stylesheet,
the brand stylesheet it imports for its ``--il-*`` colours, and its script,
whose web components lay out the page. Every other CDN request (fonts, icons,
KaTeX, the toolkit's footer API) is aborted. Before running axe, each case checks that the
stylesheets are in effect, so an unstyled page cannot pass.

Text axe cannot see is checked by hand: the axis and legend labels the
``/usage`` charts draw on a canvas use Chart.js's default ``#666`` on white,
5.7:1, which passes.

``SKIPS`` maps (path, state) to {selector: reason} for ``incomplete`` nodes
checked by hand. ``KNOWN_FAILURES`` maps (path, state, theme) to the selectors
that still fail; a listed selector that passes fails the test too, so the list
can only shrink.
"""
from contextlib import contextmanager
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lumen.extensions import db
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.model_config import ModelConfig
from lumen.models.model_endpoint import ModelEndpoint
from tests.conftest import make_group_with_member, make_project
from tests.ui.test_key_tables import (
    BOOTSTRAP_JS,
    BOOTSTRAP_JS_URL,
    ORIGIN,
    _seed_keys,
    _seed_privileged_keys,
)
from tests.ui.test_models_filter_browser import BOOTSTRAP_CSS, BOOTSTRAP_CSS_URL

VENDOR = Path(__file__).parent.parent / "fixtures" / "vendor"
AXE_JS = VENDOR / "axe-core-4.14.1.min.js"
TOOLKIT_CSS_URL = "https://cdn.toolkit.illinois.edu/3/toolkit.css"
TOOLKIT_JS_URL = "https://cdn.toolkit.illinois.edu/3/toolkit.js"
BRAND_CSS_URL = "https://cdn.brand.illinois.edu/illinois.css"

# CDN URL -> (content type, pinned copy).
VENDORED = {
    BOOTSTRAP_CSS_URL: ("text/css", BOOTSTRAP_CSS),
    BOOTSTRAP_JS_URL: ("application/javascript", BOOTSTRAP_JS),
    TOOLKIT_CSS_URL: ("text/css", VENDOR / "illinois-toolkit-3.css"),
    TOOLKIT_JS_URL: ("application/javascript", VENDOR / "illinois-toolkit-3.js"),
    BRAND_CSS_URL: ("text/css", VENDOR / "illinois-brand.css"),
}

THEMES = ["default", "illinois", "uic", "uis"]

# (path, state, selectors the page must contain): the help index with its
# active sidebar link, and a help page with inline code, a table, a blockquote
# and a link inside the blockquote. The selectors prove the page under test was
# rendered, not an error page.
CASES = [
    ("/help/", "default", ["#helpSidebar .nav-link.active[aria-current=page]"]),
    ("/help/projects", "default", [
        "#helpSidebar .nav-link.active[aria-current=page]",
        ".help-markdown p > code", ".help-markdown table td", ".help-markdown blockquote a",
    ]),
]

# Every entry needs a written reason; the test fails on an empty one.
_SELECT = ("Bootstrap draws the chevron of a .form-select as a background image, so axe cannot tell "
           "the background; checked by hand: its text is #212529 on white, 16.1:1, in every theme")
# uic theme, admin: at 1280px the nav wraps to three rows in the 80px header and
# the top rows move above the page, so the "Audit log" link is partly cut off. That
# is a layout problem; the link's colour, #001e62 on #f5f5f5, is 14.1:1.
_UIC_AUDIT = ("uic header: the admin nav overflows the header at 1280px, so axe sees the link partly hidden; "
              "checked by hand: #001e62 on #f5f5f5, 14.1:1")
SKIPS: dict[tuple[str, str], dict[str, str]] = {
    ("/profile", "keys, revoked shown, coin limit"): {'a[href$="audit"]': _UIC_AUDIT},
    ("/profile", "projects tab, unlimited coins"): {'a[href$="audit"]': _UIC_AUDIT},
    ("/profile", "models tab"): {'a[href$="audit"]': _UIC_AUDIT},
    ("/profile", "new key dialog, generating"): {"#key-type-select": _SELECT, "#key-ttl-select": _SELECT},
    ("/profile", "new key dialog, key generated"): {"#key-type-select": _SELECT, "#key-ttl-select": _SELECT},
    ("/profile", "edit expiry dialog"): {"#edit-key-ttl-select": _SELECT},
}

KNOWN_FAILURES: dict[tuple[str, str, str], set[str]] = {}

STYLESHEET_LOADED = """async theme => {
    const missing = [];
    if (!getComputedStyle(document.body).getPropertyValue('--bs-body-color').trim()) {
        missing.push('Bootstrap: --bs-body-color is not set on <body>');
    }
    const btn = document.createElement('button');
    btn.className = 'btn';
    document.body.append(btn);
    const padding = getComputedStyle(btn).paddingLeft;
    btn.remove();
    if (padding !== '12px') missing.push(`Bootstrap: .btn padding-left is ${padding}, not 12px`);
    if (theme === 'illinois'
        && !getComputedStyle(document.documentElement).getPropertyValue('--il-blue').trim()) {
        missing.push('Illinois toolkit: --il-blue is not set');
    }
    if (theme === 'illinois') {
        // The toolkit's web components lay the page out; wait for them.
        const timeout = new Promise(resolve => setTimeout(resolve, 5000));
        await Promise.race([customElements.whenDefined('ilw-page'), timeout]);
        if (!customElements.get('ilw-page')) missing.push('Illinois toolkit: ilw-page is not defined');
    }
    return missing;
}"""

# Height that shows every line of the page at once: the document's, or that of a
# scrolling container (full-height pages scroll inside themselves).
CONTENT_HEIGHT = """() => Math.max(document.documentElement.scrollHeight,
    ...[...document.querySelectorAll('*')]
        .filter(el => ['auto', 'scroll'].includes(getComputedStyle(el).overflowY))
        .map(el => el.getBoundingClientRect().top + el.scrollHeight))"""

RUN_AXE = """async context => {
    const results = await axe.run(context ? document.querySelector(context) : document, {
        runOnly: {type: 'rule', values: ['color-contrast']},
        resultTypes: ['violations', 'incomplete'],
        elementRef: true,
    });
    const nodes = kind => results[kind].flatMap(rule => rule.nodes).map(node => {
        const check = node.any[0] || {};
        const data = check.data || {};
        return {
            kind,
            element: node.element,
            symbolsOnly: data.messageKey === 'nonBmp',
            selector: node.target.join(' '),
            fg: data.fgColor, bg: data.bgColor,
            ratio: data.contrastRatio, expected: data.expectedContrastRatio,
            reason: check.message,
        };
    });
    const found = [...nodes('violations'), ...nodes('incomplete')];
    // axe leaves text made only of symbols (the sort arrows, a check mark in a
    // badge) incomplete. Measure it with axe's own colour functions and hold it
    // to the same ratio as other text.
    axe.setup(document);
    try {
        for (const node of found.filter(n => n.symbolsOnly)) {
            const {color} = axe.commons;
            const bg = color.getBackgroundColor(node.element, []);
            const fg = bg && color.getForegroundColor(node.element, false, bg);
            if (!bg || !fg) continue;
            const style = getComputedStyle(node.element);
            const result = color.hasValidContrastRatio(bg, fg, parseFloat(style.fontSize),
                                                       parseFloat(style.fontWeight) >= 700);
            Object.assign(node, {
                kind: result.isValid ? 'passed' : 'violations',
                fg: fg.toHexString(), bg: bg.toHexString(),
                ratio: Math.round(result.contrastRatio * 100) / 100, expected: `${result.expectedContrastRatio}:1`,
            });
        }
    } finally {
        axe.teardown();
    }
    return found.filter(n => n.kind !== 'passed').map(({element, symbolsOnly, ...rest}) => rest);
}"""


@contextmanager
def _theme(app, name):
    old_theme, old_name = app.config["THEME"], app.config["THEME_NAME"]
    app.config["THEME"] = app.config["THEME_CACHE"][name]
    app.config["THEME_NAME"] = name
    try:
        yield
    finally:
        app.config["THEME"], app.config["THEME_NAME"] = old_theme, old_name


def _page_opener(client, browser):
    """Return (open(path) -> page, pages), answering same-origin requests with client."""
    def handle(route, request):
        if request.url in VENDORED:
            content_type, path = VENDORED[request.url]
            # base.html loads Bootstrap with crossorigin + integrity, so it needs CORS.
            route.fulfill(status=200, content_type=content_type,
                          headers={"Access-Control-Allow-Origin": "*"}, body=path.read_bytes())
            return
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        # Forward method and body as sent, so later cases can submit forms and dialogs.
        with client.open(url.path + (f"?{url.query}" if url.query else ""), method=request.method,
                         data=request.post_data_buffer,
                         content_type=request.headers.get("content-type")) as resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

    pages = []

    def _open(path):
        # Bootstrap turns its fades off for reduced motion, so a tab or dialog is
        # fully opaque once it is shown, and axe measures its final colours.
        page = browser.new_page(reduced_motion="reduce")
        pages.append(page)
        page.set_default_timeout(10_000)
        page.route("**/*", handle)
        response = page.goto(f"{ORIGIN}{path}")
        assert response.status == HTTPStatus.OK, f"{path} answered {response.status}"
        return page

    return _open, pages


@pytest.fixture
def open_page(auth_client, browser):
    """Return open(path) -> page, answering same-origin requests with auth_client."""
    _open, pages = _page_opener(auth_client, browser)
    yield _open
    for page in pages:
        page.close()


@pytest.fixture
def admin_open_page(admin_client, browser):
    """Like open_page, as an admin in admin mode."""
    _open, pages = _page_opener(admin_client, browser)
    yield _open
    for page in pages:
        page.close()


def _show_everything(page):
    """Grow the viewport until nothing scrolls: axe cannot read the colours
    behind text that is scrolled out of view."""
    for _ in range(3):
        height = page.evaluate(CONTENT_HEIGHT)
        if height <= page.viewport_size["height"]:
            return
        page.set_viewport_size({"width": page.viewport_size["width"], "height": int(height) + 1})


def _describe(node):
    if node["kind"] == "violations":
        return f"{node['selector']}: {node['fg']} on {node['bg']} is {node['ratio']}:1, needs {node['expected']}"
    # axe only knows a ratio for an incomplete node when it found both colours.
    ratio = f", {node['ratio']}:1" if node["ratio"] is not None else ""
    return f"{node['selector']}: incomplete, {node['reason']} ({node['fg']} on {node['bg']}{ratio})"


def _assert_contrast(page, path, state, theme, expected, context=None):
    """Fail on every contrast problem axe finds on the open page (or inside `context`)."""
    skips = SKIPS.get((path, state), {})
    assert all(reason.strip() for reason in skips.values()), f"SKIPS entry without a reason for {path} ({state})"
    absent = [selector for selector in expected if page.locator(selector).count() == 0]
    assert absent == [], f"{path} ({state}) does not contain {absent}"
    missing = page.evaluate(STYLESHEET_LOADED, theme)
    assert missing == [], f"stylesheet not loaded on {path}: {missing}"
    _show_everything(page)
    # Measure only once nothing fades any more: text half faded in fails or passes by timing.
    page.evaluate("() => Promise.all(document.getAnimations().map(animation => animation.finished))")
    page.add_script_tag(content=AXE_JS.read_text())
    nodes = page.evaluate(RUN_AXE, context)

    found = {}
    for node in nodes:
        if node["kind"] == "incomplete" and node["selector"] in skips:
            continue
        found.setdefault(node["selector"], _describe(node))
    known = KNOWN_FAILURES.get((path, state, theme), set())
    new = [text for selector, text in sorted(found.items()) if selector not in known]
    fixed = sorted(known - found.keys())
    assert not new, f"contrast failures on {path} ({state}, {theme}):\n" + "\n".join(new)
    assert not fixed, f"now passing on {path} ({state}, {theme}), remove from KNOWN_FAILURES: {fixed}"


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("path", "state", "expected"), CASES)
def test_text_contrast(app, open_page, path, state, expected, theme):
    with _theme(app, theme):
        page = open_page(path)
        _assert_contrast(page, path, state, theme, expected)


# --- /profile ---------------------------------------------------------------
# The admin's own profile in admin mode, which shows every control the page
# has: normal keys (live, never expiring, expired, revoked), admin and
# monitoring keys, a group, a managed project and models in each access and
# health state the Models tab shows. Each state below opens one tab or dialog;
# a dialog is checked on its own, since the backdrop covers the page behind it.

def _seed_profile(app, user_id, coin_limit):
    _seed_keys(app, user_id, user_id)
    _seed_privileged_keys(app, user_id)
    with app.app_context():
        make_group_with_member(user_id, name="research")
        make_project("contrast-project", owner_id=user_id)
        db.session.add(EntityLimit(entity_id=user_id, max_coins=coin_limit, refresh_coins=1, starting_coins=40))
        healthy, ack, consented, degraded, down = (
            ModelConfig(model_name=name, input_cost_per_million=1, output_cost_per_million=2, needs_ack=needs_ack)
            for name, needs_ack in (("healthy-model", False), ("ack-model", True), ("consented-model", True),
                                    ("degraded-model", False), ("down-model", False)))
        db.session.add_all([healthy, ack, consented, degraded, down])
        db.session.flush()
        db.session.add_all([
            ModelEndpoint(model_config_id=model.id, url=f"http://localhost:9999/v{i}", model_name="dummy", api_key="k",
                          healthy=is_healthy)
            for i, (model, is_healthy) in enumerate(((healthy, True), (ack, True), (consented, True),
                                                     (degraded, True), (degraded, False)))
        ])
        db.session.add(EntityModelConsent(entity_id=user_id, model_config_id=consented.id,
                                          consented_at=datetime(2026, 1, 1)))
        db.session.commit()


def _show_revoked(page):
    page.check("#show-revoked-cb")
    page.wait_for_selector("#key-tbody tr.table-secondary")


def _open_tab(name):
    def action(page):
        page.click(f"#tab-{name}")
        page.wait_for_selector(f"#pane-{name}.show")
    return action


def _new_key_generating(page):
    # Hold back the new key, so the dialog shows its state before one exists.
    page.route("**/profile/keys/generate**", lambda route, request: route.abort())
    page.click("button[data-bs-target='#apiKeyModal']")
    page.wait_for_selector("#apiKeyModal.show")
    page.wait_for_function("document.getElementById('key-display').value === '(generating…)'")


def _new_key_generated(page):
    page.click("button[data-bs-target='#apiKeyModal']")
    page.wait_for_selector("#apiKeyModal.show")
    page.wait_for_function("document.getElementById('generated-key').value !== ''")


def _rotated_key(page):
    page.click("#key-tbody .rotate-key-btn[data-name='plain-key']")
    page.wait_for_selector("#app-dialog.show")
    page.click("#app-dialog-ok")
    page.wait_for_selector("#rotatedKeyModal.show")
    page.wait_for_function("document.getElementById('rotated-key-display').value !== ''")


def _edit_expiry(page):
    page.click("#key-tbody .ttl-key-btn[data-name='plain-key']")
    page.wait_for_selector("#keyTtlModal.show")


# (state, coin limit, action, selectors the state must contain, axe context)
PROFILE_CASES = [
    ("keys, revoked shown, coin limit", 100, _show_revoked, [
        "#key-tbody tr.table-secondary", "#key-tbody .badge", "#priv-key-tbody tr", ".profile-stat-card .badge",
        "#coins-left-bar", "#key-table th.sort-asc, #key-table th.sort-desc",
    ], None),
    ("projects tab, unlimited coins", -2, _open_tab("projects"), [
        "#project-tbody td a", ".profile-stat-card .text-success",
    ], None),
    ("models tab", 100, _open_tab("models"), [
        "#model-tbody .badge.bg-success", "#model-tbody .ack-btn", "#model-tbody .consent-info-btn",
        "#model-tbody .badge.bg-warning", "#model-tbody .badge.bg-danger",
    ], None),
    ("new key dialog, generating", 100, _new_key_generating, ["#key-type-select"], "#apiKeyModal"),
    ("new key dialog, key generated", 100, _new_key_generated, ["#save-key-btn:enabled"], "#apiKeyModal"),
    ("rotated key dialog", 100, _rotated_key, ["#rotated-key-name"], "#rotatedKeyModal"),
    ("edit expiry dialog", 100, _edit_expiry, ["#edit-key-ttl-select"], "#keyTtlModal"),
]


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("state", "coin_limit", "action", "expected", "context"), PROFILE_CASES,
                         ids=[case[0] for case in PROFILE_CASES])
def test_profile_text_contrast(app, admin_open_page, admin_user, state, coin_limit, action, expected, context,
                               theme):
    _seed_profile(app, admin_user["id"], coin_limit)
    with _theme(app, theme):
        page = admin_open_page("/profile")
        page.wait_for_selector("#key-tbody tr td .ttl-key-btn")
        action(page)
        _assert_contrast(page, "/profile", state, theme, expected, context)
