"""Text colour contrast (WCAG 2.2 SC 1.4.3) of rendered pages, in every theme.

Each case opens a page in headless Chromium, with every same-origin request
answered by the Flask test client, and runs axe-core's ``color-contrast`` rule
on it. axe computes the colours the browser really paints (alpha, layered
backgrounds, badges, rows rendered by JavaScript), so it is the source of
truth: a case fails on every ``violations`` node and on every ``incomplete``
node (a colour axe could not work out) that ``SKIPS`` does not explain.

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
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN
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
SKIPS: dict[tuple[str, str], dict[str, str]] = {}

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

RUN_AXE = """async () => {
    const results = await axe.run(document, {
        runOnly: {type: 'rule', values: ['color-contrast']},
        resultTypes: ['violations', 'incomplete'],
    });
    const nodes = kind => results[kind].flatMap(rule => rule.nodes).map(node => {
        const check = node.any[0] || {};
        const data = check.data || {};
        return {
            kind,
            selector: node.target.join(' '),
            fg: data.fgColor, bg: data.bgColor,
            ratio: data.contrastRatio, expected: data.expectedContrastRatio,
            reason: check.message,
        };
    });
    return [...nodes('violations'), ...nodes('incomplete')];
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


@pytest.fixture
def open_page(auth_client, browser):
    """Return open(path) -> page, answering same-origin requests with auth_client."""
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
        with auth_client.open(url.path + (f"?{url.query}" if url.query else ""), method=request.method,
                              data=request.post_data_buffer,
                              content_type=request.headers.get("content-type")) as resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

    pages = []

    def _open(path):
        page = browser.new_page()
        pages.append(page)
        page.set_default_timeout(10_000)
        page.route("**/*", handle)
        response = page.goto(f"{ORIGIN}{path}")
        assert response.status == HTTPStatus.OK, f"{path} answered {response.status}"
        return page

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


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("path", "state", "expected"), CASES)
def test_text_contrast(app, open_page, path, state, expected, theme):
    skips = SKIPS.get((path, state), {})
    assert all(reason.strip() for reason in skips.values()), f"SKIPS entry without a reason for {path} ({state})"
    with _theme(app, theme):
        page = open_page(path)
        absent = [selector for selector in expected if page.locator(selector).count() == 0]
        assert absent == [], f"{path} ({state}) does not contain {absent}"
        missing = page.evaluate(STYLESHEET_LOADED, theme)
        assert missing == [], f"stylesheet not loaded on {path}: {missing}"
        _show_everything(page)
        page.add_script_tag(content=AXE_JS.read_text())
        nodes = page.evaluate(RUN_AXE)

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
