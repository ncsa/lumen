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
import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from flask import abort
from markupsafe import Markup
from sqlalchemy import select

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.models.entity_limit import EntityLimit
from lumen.models.entity_manager import EntityManager
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
from lumen.models.group_rule import GroupRule
from lumen.models.message import Message
from lumen.models.model_config import ModelConfig
from lumen.models.model_endpoint import ModelEndpoint
from lumen.services.audit import ERASED_USER_TOKEN, group_ref, project_ref, record_audit, user_ref
from lumen.timeutils import utcnow
from tests.conftest import make_group_with_member, make_project
from tests.ui.conftest import VENDOR_JS
from tests.ui.test_key_tables import (
    BOOTSTRAP_JS,
    BOOTSTRAP_JS_URL,
    ORIGIN,
    _seed_keys,
    _seed_privileged_keys,
)
from tests.ui.test_models_filter_browser import BOOTSTRAP_CSS, BOOTSTRAP_CSS_URL
from tests.ui.test_usage_fetches import CHART_STUB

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
    # The renderers /chat loads.
    **{url: ("application/javascript", path) for url, path in VENDOR_JS.items()},
}

THEMES = ["default", "illinois", "uic", "uis"]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# An authorization-code request (/oauth/authorize) for a key with this name: its
# consent page shows the destination, and for "contrast-key", which the user
# already has, the existing-key block with Approve disabled until it is ticked.
AUTHORIZE = ("/oauth/authorize?response_type=code&client_id=lumen-cli&name={key_name}"
             "&redirect_uri=http://localhost:8123/callback&state=contrast&code_challenge_method=S256"
             "&code_challenge=" + "A" * 43)
AUTHORIZE_NEW = AUTHORIZE.format(key_name="contrast-new")
AUTHORIZE_EXISTING = AUTHORIZE.format(key_name="contrast-key")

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
    ("/connect", "user, default"): {"#connect-model": _SELECT},
    ("/device?code={device_code}", "user, consent"): {"#consent-key-ttl": _SELECT},
    (AUTHORIZE_NEW, "user, code flow, new key"): {"#consent-key-ttl": _SELECT},
    (AUTHORIZE_EXISTING, "user, code flow, existing key"): {"#consent-key-ttl": _SELECT},
    ("/usage", "user, with data"): {"#period-select": _SELECT},
    ("/usage", "admin, with data"): {"#period-select": _SELECT},
    ("/projects", "user, active and inactive"): {"#project-per-page": _SELECT},
    ("/projects", "admin, active and inactive"): {"#project-per-page": _SELECT},
    ("/groups", "user, active and inactive"): {"#group-per-page": _SELECT},
    ("/groups", "admin, active and inactive"): {"#group-per-page": _SELECT},
    ("/groups/{group}", "user, members"): {"#member-per-page": _SELECT},
    ("/groups/{group}", "admin, members"): {"#member-per-page": _SELECT},
    ("/groups/{group}", "admin, rules tab"): {"#rule-match-1": _SELECT},
    ("/admin/users", "admin, default"): {"#perPage": _SELECT},
    ("/admin/config", "admin, default"): {"#a-theme": _SELECT, "#db-logging": _SELECT, "#log-level": _SELECT},
    ("/admin/audit", "admin, every action kind"): {"#f-actor-mode": _SELECT, "#f-target": _SELECT, "#perPage": _SELECT},
}

# Recorded by the full-site inventory; the later fixes empty it page group by page group.
# Inline code in the Connect page's grey notes: #c32a74 on #e2e3e5, 4.18:1.
_CONNECT_CODE = {
    '#pane-opencode > .mt-2.alert-secondary[role="note"] > code:nth-child(3)',
    '#pane-opencode > .mt-2.alert-secondary[role="note"] > ul > li:nth-child(1) > code',
    '#pane-opencode > .mt-2.alert-secondary[role="note"] > ul > li:nth-child(2) > code',
    '.mt-2.alert-secondary[role="note"] > code:nth-child(4)',
    "code:nth-child(6)",
    "li:nth-child(3) > code",
}
# The audit log's key buttons and model links in an open action: #0d6efd on #f8f9fa, 4.26:1.
_AUDIT_LINKS = {
    '.audit-child:nth-child(1) > td[data-label="Key"] > .audit-key.btn-link.btn-sm',
    '.audit-child:nth-child(2) > td[data-label="Key"] > .audit-key.btn-link.btn-sm',
    'a[href$="healthy-model"]',
}
KNOWN_FAILURES: dict[tuple[str, str, str], set[str]] = {
    # Shared chrome and public pages.
    **{("/connect", "user, default", theme): set(_CONNECT_CODE) for theme in THEMES},
    # The consent page's outline-warning acknowledge button, in both flows: #ffc107 on white, 1.63:1.
    **{("/device?code={device_code}", "user, consent", theme): {".btn-sm"} for theme in THEMES},
    **{(AUTHORIZE_NEW, "user, code flow, new key", theme): {".btn-sm"} for theme in THEMES},
    **{(AUTHORIZE_EXISTING, "user, code flow, existing key", theme): {".btn-sm"} for theme in THEMES},
    # Chat, usage and models. The message info icon is #a9adb1 on #f8f9fa, 2.14:1; a link in an
    # assistant reply is #0d6efd on the theme's bubble colour.
    **{("/chat", "user, conversation", theme): {".info-icon", 'a[href$="example.com"]'} for theme in THEMES},
    # Projects, groups and admin pages. The config editor's Reset button is #6c757d on #f8f9fa, 4.44:1.
    **{("/admin/config", "admin, default", theme): {"#btn-reset"} for theme in THEMES},
    **{("/admin/audit", "admin, every action kind", theme): set(_AUDIT_LINKS) for theme in ("default", "uic", "uis")},
}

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

    def _open(path, status=HTTPStatus.OK, prepare=None):
        # Bootstrap turns its fades off for reduced motion, so a tab or dialog is
        # fully opaque once it is shown, and axe measures its final colours.
        page = browser.new_page(reduced_motion="reduce")
        pages.append(page)
        page.set_default_timeout(10_000)
        page.route("**/*", handle)
        if prepare:
            prepare(page)  # routes added later take precedence over handle
        response = page.goto(f"{ORIGIN}{path}")
        assert response.status == status, f"{path} answered {response.status}, expected {status}"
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
        # Row ids carry the seeded rows' uuids, which differ on every run.
        node["selector"] = UUID_RE.sub("<uuid>", node["selector"])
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


# --- Every other page ---------------------------------------------------------
# Each page as the users who see it differently: signed out ("anon"), a normal
# user ("user", a manager of the seeded project and a member of both groups) and
# an admin in admin mode ("admin"). Every page built on base.html also shows the
# announcement banner and one flash message per alert category base.html renders.
# Paths name the seeded rows by their key in _seed_site; that template, not the
# real path, is the key in KNOWN_FAILURES and SKIPS.

FLASH_CATEGORIES = ["success", "danger", "warning", "info", "secondary"]
ANNOUNCEMENT = Markup('Scheduled maintenance on Friday. <a href="/help/">Read more</a>')
# /usage reads its numbers from TimescaleDB views, which the SQLite test database
# lacks, so the page gets them from these stubs (#stat-* cards and the heatmap).
USAGE_SUMMARY = {"requests": 1234, "tokens": 5_678_901, "cost": 12.5, "new_users": 3,
                 "last_active": "2026-12-01T12:00:00Z"}
USAGE_HEATMAP = [{"dow": dow, "hour": hour, "count": (dow + 1) * (hour + 1)} for dow in range(7) for hour in range(24)]


def _seed_site(app, user_id, admin_id):
    """Seed every state the pages below show; return {name: public id} for their paths."""
    now = utcnow().replace(microsecond=0)
    with app.app_context():
        user, admin = db.session.get(Entity, user_id), db.session.get(Entity, admin_id)
        other = Entity(entity_type="user", email="other@example.com", name="Other User", initials="OU", active=True)
        db.session.add_all([other, Entity(entity_type="user", email="gone@example.com", name="Inactive User",
                                          initials="IU", active=False)])
        db.session.flush()

        # Models in each health and access state, one with an admin notice, one only the admin may use.
        models = {}
        for name, needs_ack, early_access, notice, owner in (
            ("healthy-model", False, False, "Responses may be **slow** this week.", None),
            ("degraded-model", False, False, None, None),
            ("down-model", False, False, None, None),
            ("ack-model", True, True, None, None),
            ("consented-model", True, False, None, None),
            ("private-model", False, False, None, admin_id),
        ):
            models[name] = ModelConfig(model_name=name, input_cost_per_million=1, output_cost_per_million=2,
                                       needs_ack=needs_ack, early_access=early_access, notice=notice,
                                       ack_message="Read the terms first." if needs_ack else None,
                                       owner_entity_id=owner, description=f"The {name}.")
        db.session.add_all(models.values())
        db.session.flush()
        endpoints = [("healthy-model", True), ("degraded-model", True), ("degraded-model", False),
                     ("down-model", False), ("ack-model", True), ("consented-model", True), ("private-model", True)]
        db.session.add_all([
            ModelEndpoint(model_config_id=models[name].id, url=f"http://localhost:9999/v{i}", model_name="dummy",
                          api_key="k", healthy=healthy)
            for i, (name, healthy) in enumerate(endpoints)
        ])
        db.session.add(EntityModelConsent(entity_id=user_id, model_config_id=models["consented-model"].id,
                                          consented_at=datetime(2026, 1, 1)))

        # Projects: an active one the admin owns with the user as manager and another member as user,
        # with live, expired and revoked keys; an inactive one the user owns.
        project = make_project("contrast-project", owner_id=admin_id)
        db.session.add_all([
            EntityManager(user_entity_id=user_id, project_entity_id=project.id, role="manager"),
            EntityManager(user_entity_id=other.id, project_entity_id=project.id, role="user"),
        ])
        make_project("inactive-project", owner_id=user_id, active=False)
        db.session.add_all([
            APIKey(entity_id=project.id, created_by_entity_id=user_id, name="project-key", key_hash="a" * 64,
                   key_hint="sk_proj...000a", expires_at=now + timedelta(days=3)),
            APIKey(entity_id=project.id, created_by_entity_id=user_id, name="expired-project-key",
                   key_hash="b" * 64, key_hint="sk_proj...000b", expires_at=now - timedelta(days=1),
                   revoked_at=now - timedelta(days=1)),
            APIKey(entity_id=project.id, created_by_entity_id=user_id, name="revoked-project-key",
                   key_hash="c" * 64, key_hint="sk_proj...000c", revoked_at=now - timedelta(days=2),
                   revoked_by_entity_id=admin_id),
        ])

        # The user's own key that the authorization-code consent page offers to replace.
        db.session.add(APIKey(entity_id=user_id, created_by_entity_id=user_id, name="contrast-key",
                              key_hash="d" * 64, key_hint="sk_user...000d", created_at=now - timedelta(days=5)))

        # Groups: an active one the admin owns, with a rule, and an inactive one; the user is in both.
        group = Group(name="contrast-group", active=True, description="People in the contrast test.")
        inactive_group = Group(name="inactive-group", active=False)
        db.session.add_all([group, inactive_group])
        db.session.flush()
        db.session.add_all([
            GroupMember(group_id=group.id, entity_id=admin_id, is_owner=True),
            GroupMember(group_id=group.id, entity_id=user_id),
            GroupMember(group_id=group.id, entity_id=project.id),
            GroupMember(group_id=inactive_group.id, entity_id=user_id),
            GroupRule(group_id=group.id, field="affiliation", match="contains", value="staff"),
        ])

        # A conversation for each signed-in user: a question with an attached document, and an
        # answer with its thinking and token counts.
        for owner_id in (user_id, admin_id):
            conversation = Conversation(entity_id=owner_id, title="Contrast chat", model="healthy-model")
            db.session.add(conversation)
            db.session.flush()
            db.session.add_all([
                Message(conversation_id=conversation.id, role="user", created_at=datetime(2026, 1, 2, 3, 4, 5),
                        content="[Document: notes.md]\n\nThe notes.\n\n---\n\nSummarise `notes.md`, please."),
                Message(conversation_id=conversation.id, role="assistant", created_at=datetime(2026, 1, 2, 3, 4, 6),
                        content="A **summary** with `code` and a [link](https://example.com).",
                        thinking="The user wants a short summary.",
                        input_tokens=30, output_tokens=12, thinking_tokens=5),
            ])

        # One audit action of each kind, as scripts/screenshots.py seeds them for audit-log.png.
        key = db.session.execute(select(APIKey).filter_by(name="project-key")).scalar_one()

        def at(hours):
            return now - timedelta(hours=6 - hours)

        signup = record_audit(user, "signup", actor=user, created_at=at(0))
        record_audit(user, "group", None, group_ref(group), note="auto-join", part_of=signup)
        record_audit(other, "role", None, "manager", note=project_ref(project), actor=admin, created_at=at(1))
        created = record_audit(key, "created", actor=user, created_at=at(2))
        record_audit(key, "owner", None, project_ref(project), part_of=created)
        record_audit(key, "key_type", None, "normal", part_of=created)
        reload = record_audit("config", "config.yaml reload", note="reload", created_at=at(3))
        record_audit(("config", "rate_limiting"), "rate_limiting.chat", "60/minute", "120/minute", part_of=reload)
        record_audit(models["healthy-model"], "input_cost_per_million", "1", "2", part_of=reload)
        record_audit(project, "owner", ERASED_USER_TOKEN, user_ref(admin), actor=admin, created_at=at(4))
        record_audit("user", "erased", created_at=at(5))
        db.session.commit()
        return {"project": project.uuid, "group": group.uuid, "user": user.uuid}


def _sign_in(client, user, admin):
    """Sign `user` in (None: stay signed out) and queue one flash message per alert category."""
    with client.session_transaction() as sess:
        if user:
            sess.update(entity_uuid=user["uuid"], entity_name=user["name"], initials=user["initials"],
                        gravatar_hash=user["gravatar_hash"], admin_mode=admin)
        sess["_flashes"] = [(category, f"A {category} message.") for category in FLASH_CATEGORIES]


def _device_code(client):
    """Start a device-code key request; return its user code for the consent page."""
    resp = client.post("/oauth/device_authorization",
                       data={"client_id": "lumen-cli", "name": "contrast-check", "author": "lumen"})
    assert resp.status_code == HTTPStatus.OK
    return resp.get_json()["user_code"]


def _wait(selector):
    def action(page):
        page.wait_for_selector(selector)
    return action


def _click(selector, then):
    def action(page):
        page.click(selector)
        page.wait_for_selector(then)
    return action


def _chat_conversation(page):
    # Dispatched, not clicked: in the illinois theme the toolkit footer can cover
    # the sidebar while ilw-page lays the page out.
    page.dispatch_event(".conv-item", "click")
    page.wait_for_selector(".chat-bubble-user .attach-chip")
    page.eval_on_selector(".thinking-block", "details => { details.open = true; }")
    page.wait_for_selector(".thinking-block[open] .thinking-text")


def _usage_stubs(page):
    # Installed before the first load: a reload would render the page again
    # without the flash messages, which the first render consumed.
    page.add_init_script(CHART_STUB)
    for endpoint, body in (("summary", USAGE_SUMMARY), ("heatmap", USAGE_HEATMAP)):
        page.route(f"**/api/usage/{endpoint}?**", lambda route, request, body=body: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(body)))


def _usage_with_data(page):
    page.wait_for_function("document.getElementById('stat-tokens').textContent === '5.7 million'")
    page.wait_for_selector("#heatmap-body td")


_usage_with_data.prepare = _usage_stubs


def _project_keys(page):
    page.click("#tab-keys")
    page.wait_for_selector("#pane-keys.show")
    page.check("#show-revoked-cb")
    page.wait_for_selector("#pane-keys .badge.bg-secondary")


def _open_audit_action(page):
    page.wait_for_selector("#auditBody tr.audit-action")
    page.click("#auditBody tr.audit-action:has-text('Config reloaded') .audit-toggle")
    page.wait_for_selector("#auditBody tr.audit-action.is-open")


def _server_error(monkeypatch, app):
    def fail():
        abort(HTTPStatus.INTERNAL_SERVER_ERROR)
    monkeypatch.setitem(app.view_functions, "help_bp.index_page", fail)


# (user, path, state, status, setup(monkeypatch, app) or None, action or None,
#  selectors the state must contain, axe context)
SITE_CASES = [
    # Shared chrome and public pages.
    ("anon", "/", "signed out", HTTPStatus.OK, None, None, ["a[href*='login']"], None),
    ("user", "/admin/users", "403", HTTPStatus.FORBIDDEN, None, None, [".announcement-banner", ".alert-secondary"],
     None),
    ("user", "/contrast-missing", "404", HTTPStatus.NOT_FOUND, None, None, [".alert-success"], None),
    ("user", "/help/", "500", HTTPStatus.INTERNAL_SERVER_ERROR, _server_error, None, [".alert-danger"], None),
    ("user", "/connect", "default", HTTPStatus.OK, None, None, [".alert-warning"], None),
    ("user", "/device", "code entry", HTTPStatus.OK, None, None, ["input"], None),
    ("user", "/device?code={device_code}", "consent", HTTPStatus.OK, None, None, ["form"], None),
    ("user", "/device/error", "unknown code", HTTPStatus.BAD_REQUEST, None, None, ["h1"], None),
    ("user", AUTHORIZE_NEW, "code flow, new key", HTTPStatus.OK, None, None,
     ["p.text-break.text-muted", "#consent-key-ttl", "#approve-btn:enabled"], None),
    ("user", AUTHORIZE_EXISTING, "code flow, existing key", HTTPStatus.OK, None, None,
     ["p.text-break.text-muted", "#overwrite-key", ".form-check .form-text", "#approve-btn:disabled"], None),
    # Chat, usage and models.
    ("user", "/chat", "conversation", HTTPStatus.OK, None, _chat_conversation,
     [".chat-bubble-user", ".chat-bubble-assistant", ".msg-meta", ".attach-chip"], None),
    ("user", "/usage", "with data", HTTPStatus.OK, None, _usage_with_data, ["#stat-last-active"], None),
    ("admin", "/usage", "with data", HTTPStatus.OK, None, _usage_with_data, ["#all-users-check"], None),
    ("user", "/models", "every health and access state", HTTPStatus.OK, None, None, [
        ".model-health[data-health=ok]", ".model-health[data-health=degraded]",
        ".model-health[data-health=down]", ".model-row-ack .ack-btn", "li[data-model=consented-model]",
    ], None),
    ("user", "/models", "access list open", HTTPStatus.OK, None,
     _click("li[data-model=ack-model] .model-row-toggle", "li[data-model=ack-model] .collapse.show"),
     ["li[data-model=ack-model] .model-access-list"], None),
    ("admin", "/models", "every health and access state", HTTPStatus.OK, None, None,
     ["li[data-model=private-model]"], None),
    ("user", "/models/healthy-model", "healthy, notice", HTTPStatus.OK, None, None, ["#model-notice"], None),
    ("user", "/models/degraded-model", "degraded", HTTPStatus.OK, None, None, [".badge.bg-warning"], None),
    ("user", "/models/down-model", "down", HTTPStatus.OK, None, None, [".badge.bg-danger"], None),
    ("user", "/models/ack-model", "needs acknowledgement", HTTPStatus.OK, None, None,
     [".card-header.bg-warning", "#ack-open-btn", ".badge.bg-info"], None),
    ("user", "/models/ack-model", "acknowledgement dialog", HTTPStatus.OK, None, _click("#ack-open-btn", "#ackModal.show"),
     ["#ack-accept-btn"], "#ackModal"),
    ("user", "/models/consented-model", "acknowledged", HTTPStatus.OK, None, None,
     [".card.border-warning .local-datetime"], None),
    # No access: the page of a model only its owner may use answers 404 to everyone else.
    ("user", "/models/private-model", "no access", HTTPStatus.NOT_FOUND, None, None, [".alert-success"], None),
    ("admin", "/models/private-model", "admin access card", HTTPStatus.OK, None, None,
     ["#model-access-owner"], None),
    # Projects, groups and admin pages.
    ("user", "/projects", "active and inactive", HTTPStatus.OK, None, _wait("#project-tbody td a"),
     ["#project-tbody .text-danger"], None),
    ("admin", "/projects", "active and inactive", HTTPStatus.OK, None, _wait("#project-tbody td a"),
     ["#project-tbody .toggle-btn"], None),
    ("user", "/projects/{project}", "members", HTTPStatus.OK, None, None,
     [".badge.bg-primary", ".badge.bg-secondary", ".badge.bg-light"], None),
    ("user", "/projects/{project}", "keys tab, revoked shown", HTTPStatus.OK, None, _project_keys,
     ["#pane-keys .badge.bg-secondary"], None),
    ("user", "/projects/{project}", "models tab", HTTPStatus.OK, None, _click("#tab-models", "#pane-models.show"),
     ["#pane-models .badge.bg-success", "#pane-models .badge.bg-warning", "#pane-models .badge.bg-danger"], None),
    ("admin", "/projects/{project}", "members", HTTPStatus.OK, None, None, [".badge.bg-primary"], None),
    ("user", "/groups", "active and inactive", HTTPStatus.OK, None, _wait("#group-tbody td a"),
     ["#group-tbody .text-danger"], None),
    ("admin", "/groups", "active and inactive", HTTPStatus.OK, None, _wait("#group-tbody td a"),
     ["#group-tbody .text-danger"], None),
    ("user", "/groups/{group}", "members", HTTPStatus.OK, None, _wait("#member-table .badge.bg-primary"),
     ["#member-table .badge.bg-secondary"], None),
    ("admin", "/groups/{group}", "members", HTTPStatus.OK, None, _wait("#member-table .badge.bg-primary"),
     ["#member-table .badge.bg-secondary"], None),
    ("admin", "/groups/{group}", "rules tab", HTTPStatus.OK, None, _click("#tab-rules", "#pane-rules.show"),
     ["#pane-rules"], None),
    ("admin", "/admin/users", "default", HTTPStatus.OK, None, _wait("#userTableBody tr td a"),
     ["#userTableBody tr"], None),
    ("admin", "/admin/users/{user}/profile", "another user's profile", HTTPStatus.OK, None, None,
     ["#key-table"], None),
    ("admin", "/admin/config", "default", HTTPStatus.OK, None, None, ["main"], None),
    ("admin", "/admin/audit", "every action kind", HTTPStatus.OK, None, _open_audit_action,
     ["#auditBody tr.audit-detail, #auditBody tr.is-open + tr"], None),
]


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("who", "path", "state", "status", "setup", "action", "expected", "context"), SITE_CASES,
                         ids=[f"{case[0]} {case[1]} {case[2]}" for case in SITE_CASES])
def test_site_text_contrast(app, client, browser, test_user, admin_user, monkeypatch, who, path, state, status,
                            setup, action, expected, context, theme):
    ids = _seed_site(app, test_user["id"], admin_user["id"])
    monkeypatch.setitem(app.config, "APP_ANNOUNCEMENT", ANNOUNCEMENT)
    if setup:
        setup(monkeypatch, app)
    _sign_in(client, {"anon": None, "user": test_user, "admin": admin_user}[who], who == "admin")
    if "{device_code}" in path:
        ids["device_code"] = _device_code(client)
    _open, pages = _page_opener(client, browser)
    try:
        with _theme(app, theme):
            page = _open(path.format(**ids), status, prepare=getattr(action, "prepare", None))
            if action:
                action(page)
            if who != "anon":  # the landing page does not extend base.html
                hidden = [f"alert-{category}" for category in FLASH_CATEGORIES
                          if not page.locator(f".alert-{category}", has_text=f"A {category} message.").is_visible()]
                if not page.locator(".announcement-banner").is_visible():
                    hidden.append("announcement banner")
                assert hidden == [], f"{path} ({who}, {state}) does not show {hidden}"
            _assert_contrast(page, path, f"{who}, {state}", theme, expected, context)
    finally:
        for page in pages:
            page.close()
