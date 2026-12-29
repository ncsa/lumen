"""
Structural and browser WCAG 2.2 AA accessibility checks for Lumen pages.

Rules enforced (from AGENTS.md):
- <html> has lang attribute
- Core landmarks present (banner / <header>, <main>, contentinfo / <footer>) across all themes (WCAG 2.4.1)
- All <img> have non-empty alt text
- All form controls (<input>/<select>/<textarea>, excluding hidden/button/submit/reset)
  have an associated label via for/id, aria-label, aria-labelledby, or wrapping <label>
- Buttons with no visible text have aria-label
- Bootstrap modals (.modal[role=dialog] or .modal with tabindex) have aria-labelledby
- Data tables (<table> with <thead> and <tbody>) have <caption> or aria-label
- Every page has an <h1>, starts at <h1>, and heading levels do not skip (WCAG 1.3.1, 2.4.6)
- Badges carry text, so their meaning is not conveyed by colour alone
- A disabled button's aria-describedby points at visible text explaining why
- WCAG 1.4.3 / 1.4.11 Color Contrast & automated WCAG 2.2 AA rules via axe-core across pages and themes
- WCAG 1.4.10 Reflow / zoom: chat input and Send button stay reachable at 150%-200% zoom with announcement banner
- WCAG 2.4.1 Skip Navigation: focused skip-to-main-content control is visible on desktop and phones
- WCAG 2.4.7 Focus Visible: tabbed controls show a distinct focus ring on :focus-visible
- WCAG 2.4.11 Focus Not Obscured: focused elements are not hidden behind overlays/sticky bars
- WCAG 2.5.7 Dragging Movements: no drag-only controls (draggable / range) without alternatives
- WCAG 2.5.8 Target Size: interactive targets meet 24×24 CSS px or the spacing exception
- WCAG 3.2.6 Consistent Help: Help stays in the same relative order before Login / Log Out
- WCAG 3.3.7 Redundant Entry: multi-step device auth carries the code forward without re-entry
- WCAG 3.3.8 Accessible Authentication: inputs allow paste and autocomplete (no paste blocking)
"""
from contextlib import contextmanager
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select

from lumen.extensions import db, oauth
from lumen.models.api_key import APIKey
from lumen.models.conversation import Conversation
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
from lumen.models.message import Message
from lumen.models.model_config import ModelConfig
from lumen.services.config_watcher import _apply_theme
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import make_project

_ORIGIN = "http://lumen.test"
_THEMES = ("default", "illinois", "uic", "uis")
_VENDOR = Path(__file__).parent.parent / "fixtures" / "vendor"
_AXE_JS = _VENDOR / "axe-4.14.1.min.js"
_BOOTSTRAP_CSS_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/css/bootstrap.min.css"
_BOOTSTRAP_JS_URL = "https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/js/bootstrap.bundle.min.js"
_VENDOR_ASSETS = {
    _BOOTSTRAP_CSS_URL: ("text/css", _VENDOR / "bootstrap-5.3.8.min.css"),
    _BOOTSTRAP_JS_URL: ("application/javascript", _VENDOR / "bootstrap-5.3.8.bundle.min.js"),
    "https://cdn.jsdelivr.net/npm/marked@18.1.2/lib/marked.umd.js": ("application/javascript", _VENDOR / "marked-18.1.2.umd.js"),
    "https://cdn.jsdelivr.net/npm/dompurify@3.4.17/dist/purify.min.js": ("application/javascript", _VENDOR / "dompurify-3.4.17.purify.min.js"),
}


@contextmanager
def _use_theme(app, theme_name):
    """Temporarily switch the active theme and restore it afterwards."""
    prev_name = app.config.get("THEME_NAME")
    prev_theme = app.config.get("THEME")
    _apply_theme(app, {"app": {"theme": theme_name}})
    try:
        yield
    finally:
        app.config["THEME_NAME"] = prev_name
        app.config["THEME"] = prev_theme
        if app.jinja_env.cache is not None:
            app.jinja_env.cache.clear()

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _soup(html_bytes):
    return BeautifulSoup(html_bytes, "html.parser")


def _assert_lang(soup, url):
    html_tag = soup.find("html")
    assert html_tag and html_tag.get("lang"), f"{url}: <html> missing lang attribute"


def _has_top_level_landmark(soup, tag_name, role_name):
    """Return True if a top-level banner/contentinfo landmark exists outside sectioning content."""
    sectioning = {"article", "aside", "main", "nav", "section"}
    for el in soup.find_all(attrs={"role": role_name}):
        return True
    for el in soup.find_all(tag_name):
        if not el.find_parent(sectioning):
            return True
    return False


def _assert_landmarks(soup, url):
    """WCAG 2.4.1: Every page must expose banner, main, and contentinfo landmarks."""
    assert soup.find("main") or soup.find(attrs={"role": "main"}), f"{url}: no <main> landmark"
    assert _has_top_level_landmark(soup, "header", "banner"), f"{url}: no banner (<header> or role='banner') landmark"
    assert _has_top_level_landmark(soup, "footer", "contentinfo"), f"{url}: no contentinfo (<footer> or role='contentinfo') landmark"


def _assert_images_have_alt(soup, url):
    for img in soup.find_all("img"):
        alt = img.get("alt")
        assert alt is not None, f"{url}: <img src='{img.get('src')}' missing alt"
        assert alt.strip() != "", f"{url}: <img src='{img.get('src')}' has empty alt (use alt='' only for decorative images)"


def _assert_form_controls_labelled(soup, url):
    """Every visible form control must be reachable by a label."""
    label_for_ids = {lbl.get("for") for lbl in soup.find_all("label") if lbl.get("for")}

    skip_types = {"hidden", "submit", "button", "reset", "image"}
    for tag in soup.find_all(["input", "select", "textarea"]):
        if tag.name == "input" and tag.get("type", "text") in skip_types:
            continue
        # Passes if: aria-label, aria-labelledby, id in label_for_ids, or wrapped by <label>
        if tag.get("aria-label") or tag.get("aria-labelledby"):
            continue
        el_id = tag.get("id")
        if el_id and el_id in label_for_ids:
            continue
        if tag.find_parent("label"):
            continue
        assert False, (
            f"{url}: <{tag.name} id='{tag.get('id')}' type='{tag.get('type')}'> "
            f"has no associated label"
        )


def _assert_icon_buttons_labelled(soup, url):
    """Buttons with no visible text must carry aria-label."""
    for btn in soup.find_all("button"):
        # Visible text: strip all child tag text and check for non-empty content
        text = btn.get_text(strip=True)
        if text:
            continue
        aria = btn.get("aria-label") or btn.get("aria-labelledby")
        assert aria, (
            f"{url}: <button class='{btn.get('class')}'> has no visible text and no aria-label"
        )


def _assert_modals_labelled(soup, url):
    """Bootstrap modals (div.modal with tabindex=-1) must have aria-labelledby."""
    for modal in soup.find_all("div", class_="modal"):
        if modal.get("tabindex") == "-1":
            assert modal.get("aria-labelledby"), (
                f"{url}: modal id='{modal.get('id')}' missing aria-labelledby"
            )


def _assert_tables_have_captions(soup, url):
    """Data tables (with both thead and tbody) must have <caption> or aria-label."""
    for table in soup.find_all("table"):
        if not (table.find("thead") and table.find("tbody")):
            continue
        has_caption = table.find("caption") is not None
        has_aria = table.get("aria-label") or table.get("aria-labelledby")
        assert has_caption or has_aria, (
            f"{url}: data table missing <caption> or aria-label"
        )


def _assert_heading_hierarchy(soup, url):
    """Every page has an <h1>, starts at h1, and heading levels must not skip (WCAG 1.3.1, 2.4.6)."""
    levels = [int(h.name[1]) for h in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])]
    assert levels, f"{url}: page has no headings (missing <h1>)"
    assert 1 in levels, f"{url}: page is missing an <h1> heading (found {['h' + str(n) for n in levels]})"
    assert levels[0] == 1, f"{url}: first heading is h{levels[0]}, expected <h1>"
    for i in range(1, len(levels)):
        assert levels[i] <= levels[i - 1] + 1, (
            f"{url}: heading jumps from h{levels[i-1]} to h{levels[i]}"
        )




def _assert_rotated_key_modal_accessible(html_bytes, url):
    """The show-once rotated-key modal is labelled, and its key field and copy button have names."""
    soup = _soup(html_bytes)
    modal = soup.find("div", id="rotatedKeyModal")
    assert modal, f"{url}: rotated-key modal missing"
    title_id = modal.get("aria-labelledby")
    assert title_id and modal.find(id=title_id) and modal.find(id=title_id).get_text(strip=True), (
        f"{url}: rotated-key modal title missing"
    )
    assert modal.find("label", attrs={"for": "rotated-key-display"}), f"{url}: rotated key field has no label"
    assert modal.find("button", class_="btn-close").get("aria-label"), f"{url}: close button has no aria-label"
    assert modal.find("button", id="rotated-key-copy-btn").get("aria-label"), f"{url}: copy button has no aria-label"
    status = modal.find(id="rotated-key-copy-status")
    assert status and status.get("role") == "status" and status.get("aria-live") == "polite", (
        f"{url}: copy result is not announced"
    )
    # The rotate confirm uses the shared app dialog; it must be labelled too.
    dialog = soup.find("div", id="app-dialog")
    assert dialog and dialog.get("aria-labelledby") == "app-dialog-title", f"{url}: confirm dialog not labelled"


def _assert_badges_have_text(soup, url):
    """Badges must say what they mean in text, not just in colour."""
    for badge in soup.find_all(class_="badge"):
        assert badge.get_text(strip=True), f"{url}: badge {badge.get('class')} has no text"


def _assert_disabled_reasons_visible(soup, url):
    """A disabled button that describes itself must point at visible text."""
    for btn in soup.find_all("button", disabled=True):
        for ref in (btn.get("aria-describedby") or "").split():
            el = soup.find(id=ref)
            assert el, f"{url}: aria-describedby='{ref}' points at no element"
            assert el.get_text(strip=True), f"{url}: #{ref} has no text"
            assert not el.has_attr("hidden") and "visually-hidden" not in (el.get("class") or []), (
                f"{url}: #{ref} explains a disabled button but is not visible"
            )


def _assert_consistent_help(soup, url):
    """WCAG 3.2.6: Help appears in the same relative order (before Login / Log Out)."""
    utility = (
        soup.find("nav", attrs={"aria-label": "Utility"})
        or soup.find("nav", attrs={"aria-label": "Utility navigation"})
        or soup.select_one('nav[aria-label="Main navigation"] ul.ms-auto')
    )
    if utility is None:
        return
    links = [(a.get_text(strip=True), a.get("href")) for a in utility.find_all("a", href=True)]
    assert links in (
        [("Help", "/help/"), ("Log Out", "/logout")],
        [("Help", "/help/"), ("Login", "/")],
    ), f"{url}: utility help links out of order: {links}"


def _assert_no_dragging_only_controls(soup, url):
    """WCAG 2.5.7: Flag drag-only controls that lack a single-pointer alternative."""
    assert not soup.find(attrs={"draggable": "true"}), f"{url}: draggable='true' requires a single-pointer alternative"
    assert not soup.find("input", attrs={"type": "range"}), f"{url}: input[type=range] requires a single-pointer alternative"


def _assert_inputs_allow_paste(soup, url):
    """WCAG 3.3.8: Form inputs must never block copy/paste via inline handlers."""
    for tag in soup.find_all(["input", "textarea"]):
        for attr in ("onpaste", "oncopy", "oncut"):
            assert not tag.has_attr(attr), f"{url}: <{tag.name} id='{tag.get('id')}'> has {attr}"


def _run_all_checks(html_bytes, url):
    soup = _soup(html_bytes)
    _assert_lang(soup, url)
    _assert_landmarks(soup, url)
    _assert_images_have_alt(soup, url)
    _assert_form_controls_labelled(soup, url)
    _assert_icon_buttons_labelled(soup, url)
    _assert_modals_labelled(soup, url)
    _assert_tables_have_captions(soup, url)
    _assert_heading_hierarchy(soup, url)
    _assert_badges_have_text(soup, url)
    _assert_disabled_reasons_visible(soup, url)
    _assert_consistent_help(soup, url)
    _assert_no_dragging_only_controls(soup, url)
    _assert_inputs_allow_paste(soup, url)


# ---------------------------------------------------------------------------
# Page tests
# ---------------------------------------------------------------------------

def test_landing_page(client):
    resp = client.get("/")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/")


def test_chat_page_accessibility(auth_client, test_model):
    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/chat")


def test_profile_page_accessibility(auth_client):
    resp = auth_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/profile")


def test_usage_page_accessibility(auth_client):
    resp = auth_client.get("/usage")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/usage")


def test_projects_page_accessibility(auth_client):
    resp = auth_client.get("/projects")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/projects")


def test_help_page_accessibility(auth_client):
    resp = auth_client.get("/help/")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/help/")


@pytest.mark.parametrize("theme_name", _THEMES)
def test_landmarks_across_all_themes(app, auth_client, theme_name):
    """WCAG 2.4.1 (#798): Every theme exposes banner, main, and contentinfo landmarks."""
    with _use_theme(app, theme_name):
        anon = app.test_client()
        for cli, path in ((anon, "/"), (auth_client, "/models")):
            resp = cli.get(path)
            assert resp.status_code == HTTPStatus.OK
            _assert_landmarks(_soup(resp.data), f"[{theme_name}] {path}")


def test_models_page(auth_client):
    resp = auth_client.get("/models")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/models")


def test_models_page_with_access_pills(app, auth_client, test_model):
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.needs_ack = True
        model.early_access = True
        db.session.commit()
    resp = auth_client.get("/models")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/models")


def test_models_page_with_accepted_and_pending_access(app, auth_client, test_user, test_model):
    # Acknowledgment accepted (a date), early access still pending (text and button).
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.needs_ack = True
        model.early_access = True
        db.session.add(EntityModelConsent(entity_id=test_user["id"], model_config_id=test_model["id"], consented_at=datetime(2026, 1, 1)))
        db.session.commit()
    resp = auth_client.get("/models")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/models")


def test_model_detail_page_accessibility(app, auth_client, test_model):
    with app.app_context():
        db.session.get(ModelConfig, test_model["id"]).notice = "Responses may be logged for quality review."
        db.session.commit()
    url = f"/models/{test_model['model_name']}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)


def test_model_detail_page_with_notices_accessibility(app, auth_client, test_model):
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.needs_ack = True
        model.early_access = True
        model.notice = "Read the [usage policy](https://example.com/policy) first."
        model.ack_message = "Before use:\n\n- do not upload personal data\n- see the [terms](https://example.com/terms)"
        db.session.commit()
    url = f"/models/{test_model['model_name']}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    soup = _soup(resp.data)
    notice = soup.find(id="model-notice")
    assert notice is not None and notice.get("role") == "note"
    label = notice.find(id=notice.get("aria-labelledby"))
    assert label is not None and label.get_text(strip=True) == "Notice"
    assert "visually-hidden" not in (label.get("class") or [])
    ack = soup.find(id="model-ack-notice")
    assert ack is not None and ack.find("li") is not None and ack.find("a", href="https://example.com/terms")


def test_connect_page_logged_out(client):
    resp = client.get("/connect")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/connect")


def test_connect_page_logged_in(auth_client, test_model):
    resp = auth_client.get("/connect")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/connect")


def test_admin_users_page(admin_client):
    resp = admin_client.get("/admin/users")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/admin/users")


def test_admin_config_page_accessibility(admin_client):
    # The config editor's forms are client-side rendered; this checks the
    # server-rendered shell (nav, banners, dialogs) of the page.
    resp = admin_client.get("/admin/config")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/admin/config")


def test_admin_audit_page_accessibility(admin_client):
    resp = admin_client.get("/admin/audit")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/admin/audit")
    soup = _soup(resp.data)
    table = soup.find("table", id="auditTable")
    assert table.caption and table.caption.get_text(strip=True)
    assert soup.find(id="timeHeader").get("aria-sort") == "descending"
    assert [th.get_text(strip=True).rstrip("▲▼") for th in table.thead.find_all("th")] == [
        "Details", "Time", "Who", "Target", "ID", "Action"]
    # Single-open table: no Expand all / Collapse all buttons.
    assert soup.find("button", id="expandAll") is None
    assert soup.find("button", id="collapseAll") is None
    # The result count is announced when filters change it.
    assert soup.find(id="rangeLabel").get("aria-live") == "polite"
    assert soup.find(id="f-error").get("role") == "alert"
    form = soup.find("form", id="auditFilters")
    assert form.get("role") == "search" and form.get("aria-label")
    for control in form.find_all(["input", "select"]):
        assert soup.find("label", attrs={"for": control["id"]}), control["id"]


def test_admin_user_profile_page_accessibility(admin_client, test_user):
    url = f"/admin/users/{test_user['uuid']}/profile"
    resp = admin_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)


def test_own_profile_page_as_admin_accessibility(admin_client):
    # Admin mode renders the Edit User modal on the admin's own profile.
    resp = admin_client.get("/profile")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/profile")
    _assert_rotated_key_modal_accessible(resp.data, "/profile")


def test_project_detail_page_accessibility(app, admin_client):
    with app.app_context():
        from tests.conftest import make_project
        sid = make_project("a11y-svc", initials="AS").uuid
    url = f"/projects/{sid}"
    resp = admin_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    _assert_rotated_key_modal_accessible(resp.data, url)


def _project_with_members(app, member_id, member_role):
    """A project whose owner is a dedicated user, plus member_id with member_role
    and one more member of each role, so every badge and action renders."""
    from lumen.extensions import db
    from lumen.models.entity import Entity
    from lumen.models.entity_manager import EntityManager
    from tests.conftest import make_project
    with app.app_context():
        project = make_project("a11y-members", initials="AM")
        others = []
        for role in ("manager", "user"):
            other = Entity(entity_type="user", email=f"a11y-{role}@example.com",
                           name=f"A11y {role}", initials="AY", active=True)
            db.session.add(other)
            db.session.flush()
            others.append(EntityManager(user_entity_id=other.id, project_entity_id=project.id, role=role))
        db.session.add_all(others)
        if member_role == "owner":
            db.session.add(EntityManager(user_entity_id=member_id, project_entity_id=project.id))
            old_owner = project.owner_entity_id
            project.owner_entity_id = member_id
            db.session.flush()
            db.session.delete(db.session.execute(
                select(EntityManager).filter_by(user_entity_id=old_owner, project_entity_id=project.id)
            ).scalar_one())
        else:
            db.session.add(EntityManager(user_entity_id=member_id, project_entity_id=project.id, role=member_role))
        db.session.commit()
        return project.uuid


@pytest.mark.parametrize("role", ["owner", "manager", "user"])
def test_project_detail_members_tab_accessibility(app, auth_client, test_user, role):
    sid = _project_with_members(app, test_user["id"], role)
    url = f"/projects/{sid}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    soup = _soup(resp.data)
    badges = {b.get_text(strip=True) for b in soup.select("#pane-members .badge")}
    assert {"Owner", "Manager", "User"} <= badges
    if role != "user":
        role_select = soup.find("select", id="add-member-role")
        assert soup.find("label", attrs={"for": "add-member-role"}).get_text(strip=True) == "Role"
        assert role_select is not None


def test_project_detail_key_limit_reason_is_visible_text(app, auth_client, test_user):
    sid = _project_with_members(app, test_user["id"], "user")
    auth_client.post(f"/projects/{sid}/keys", json={"name": "mine", "key": "sk_a11y00000000000000000000key_0001"})
    url = f"/projects/{sid}"
    resp = auth_client.get(url)
    _run_all_checks(resp.data, url)
    soup = _soup(resp.data)
    btn = soup.find("button", string=lambda t: t and "New API Key" in t)
    assert btn.has_attr("disabled")
    note = soup.find(id=btn["aria-describedby"])
    assert "only one" in note.get_text()


def test_groups_page_accessibility(auth_client):
    resp = auth_client.get("/groups")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/groups")


def test_groups_page_as_admin_accessibility(admin_client):
    # Admin mode adds the owner search and coin fields to the create dialog.
    resp = admin_client.get("/groups")
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, "/groups")


def test_group_detail_page_accessibility(app, admin_client, admin_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.group import Group
        from lumen.models.group_member import GroupMember
        group = Group(name="a11y-group", active=True)
        db.session.add(group)
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=admin_user["id"], is_owner=True))
        db.session.commit()
        gid = group.uuid
    url = f"/groups/{gid}"
    resp = admin_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)


# ---------------------------------------------------------------------------
# OAuth key-request pages (device entry, consent, error)
# ---------------------------------------------------------------------------

def _issue_device(client):
    from lumen.extensions import limiter

    limiter.reset()
    return client.post("/oauth/device_authorization", data={
        "client_id": "lumen-cli", "name": "opencode", "author": "alice",
    }).get_json()


def test_device_code_entry_page_accessibility(auth_client):
    url = "/device"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    # WCAG 3.3.8: allow autofill/OTP managers and paste rather than disabling autocomplete.
    soup = _soup(resp.data)
    code_input = soup.find("input", id="code")
    assert code_input is not None
    assert code_input.get("autocomplete") == "one-time-code"


def test_oauth_error_page_accessibility(client):
    url = "/device/error?reason=unknown_code"
    resp = client.get(url)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    _run_all_checks(resp.data, url)


def test_oauth_consent_page_accessibility(client, auth_client):
    body = _issue_device(client)
    url = f"/device?code={body['user_code']}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    # The unverified-application warning must not rely on color alone.
    soup = _soup(resp.data)
    assert "Unverified application" in soup.get_text()
    # WCAG 3.3.7: the entered confirmation code is carried forward, never re-asked.
    assert body["user_code"] in soup.get_text()
    assert soup.find("input", attrs={"name": "code"}) is None
    # The key-expiry dropdown is labelled and submitted with the form.
    ttl = soup.find("select", id="consent-key-ttl")
    assert ttl is not None and ttl.get("name") == "ttl"
    assert ttl.find_parent("form") is not None
    label = soup.find("label", attrs={"for": "consent-key-ttl"})
    assert label is not None and label.get_text(strip=True) == "Expires after"


def test_oauth_consent_page_with_existing_key_accessibility(client, auth_client, app, test_user):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.services.crypto import hash_api_key

    raw = "sk_" + "a" * 40
    with app.app_context():
        db.session.add(APIKey(entity_id=test_user["id"], name="opencode",
                              key_hash=hash_api_key(raw), key_hint="sk_aaaa...aaaa"))
        db.session.commit()
    body = _issue_device(client)
    url = f"/device?code={body['user_code']}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    soup = _soup(resp.data)
    cb = soup.find("input", id="overwrite-key")
    assert cb is not None, "overwrite checkbox missing"
    assert soup.find("label", attrs={"for": "overwrite-key"}) is not None
    approve = soup.find("button", id="approve-btn")
    assert approve is not None and approve.get("disabled") is not None


def test_oauth_consent_page_with_ack_model_accessibility(client, auth_client, app):
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig

    with app.app_context():
        db.session.add(ModelConfig(
            model_name="a11y-ack-model", input_cost_per_million=1.0,
            output_cost_per_million=1.0, needs_ack=True,
            ack_message="Read me first.",
        ))
        db.session.commit()
    body = _issue_device(client)
    url = f"/device?code={body['user_code']}"
    resp = auth_client.get(url)
    assert resp.status_code == HTTPStatus.OK
    _run_all_checks(resp.data, url)
    soup = _soup(resp.data)
    btn = [b for b in soup.select(".ack-btn") if b.get("data-name") == "a11y-ack-model"]
    assert btn and btn[0].get("aria-label") == "Acknowledge a11y-ack-model"
    table = soup.find("table", id="consent-models")
    assert table is not None and table.find("caption") is not None
    assert "required" in table.get_text(), "state must not rely on color alone"


# ---------------------------------------------------------------------------
# Browser WCAG 2.2 AA checks (Target Size 2.5.8, Focus Not Obscured 2.4.11,
# Accessible Authentication 3.3.8, Redundant Entry 3.3.7)
# ---------------------------------------------------------------------------

# Bootstrap Icons comes from a CDN with an SRI hash, so we abort it in hermetic
# browser tests and give `.bi` its normal 1em square glyph box via add_style_tag.
_BI_STUB_CSS = ".bi { display: inline-block; width: 1em; height: 1em; vertical-align: -0.125em; }"

_WCAG22_TARGET_SIZE_JS = """() => {
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [tabindex]:not([tabindex="-1"])';
  const els = [...document.querySelectorAll(sel)].filter(el => {
    if (el.closest('[aria-hidden="true"], .modal:not(.show), [hidden], .visually-hidden')) return false;
    if (el.classList.contains('visually-hidden')) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  const isInlineLink = el => {
    if (el.tagName !== 'A') return false;
    const st = getComputedStyle(el);
    if (st.display !== 'inline') return false;
    const p = el.closest('p, li, dd, td, blockquote, .alert, .form-text');
    if (!p) return false;
    if (el.closest('nav, .nav, .navbar, .pagination, .dropdown-menu, .list-group')) return false;
    return p.textContent.trim().length > el.textContent.trim().length;
  };
  const describe = el => {
    const cls = typeof el.className === 'string' && el.className.trim()
      ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.')
      : '';
    const label = (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 30);
    return `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${cls} "${label}"`;
  };
  const items = els.map(el => {
    const r = el.getBoundingClientRect();
    return { el, r, cx: r.left + r.width / 2, cy: r.top + r.height / 2, inline: isInlineLink(el), desc: describe(el) };
  });
  const failures = [];
  for (let i = 0; i < items.length; i++) {
    const a = items[i];
    if (a.inline) continue;
    if (a.r.width >= 23.5 && a.r.height >= 23.5) continue;
    // A target nested inside another interactive control (e.g. a remove button
    // inside a clickable row) overlaps its parent and must itself be >= 24x24.
    const nestedIn = items.find((b, j) => j !== i && b.el.contains(a.el));
    if (nestedIn) {
      failures.push({ desc: a.desc, w: +a.r.width.toFixed(1), h: +a.r.height.toFixed(1), conflict: `nested in ${nestedIn.desc}` });
      continue;
    }
    // WCAG 2.5.8 spacing exception: 24px circle centered on a must not intersect
    // any other target's bounding box or another undersized target's 24px circle.
    let conflict = null;
    for (let j = 0; j < items.length; j++) {
      if (i === j) continue;
      const b = items[j];
      if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
      const nx = Math.max(b.r.left, Math.min(a.cx, b.r.right));
      const ny = Math.max(b.r.top, Math.min(a.cy, b.r.bottom));
      const dRect = Math.hypot(a.cx - nx, a.cy - ny);
      if (dRect < 11.9) {
        conflict = `rect overlap (dist=${dRect.toFixed(1)}) with ${b.desc}`;
        break;
      }
      if (b.r.width < 23.5 || b.r.height < 23.5) {
        const dCenter = Math.hypot(a.cx - b.cx, a.cy - b.cy);
        if (dCenter < 23.9) {
          conflict = `circle overlap (dist=${dCenter.toFixed(1)}) with ${b.desc}`;
          break;
        }
      }
    }
    if (conflict) {
      failures.push({ desc: a.desc, w: +a.r.width.toFixed(1), h: +a.r.height.toFixed(1), conflict });
    }
  }
  return failures;
}"""

_WCAG22_FOCUS_OBSCURED_JS = """() => {
  document.documentElement.style.scrollBehavior = 'auto';
  const sel = 'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex="0"]';
  const els = [...document.querySelectorAll(sel)].filter(el => {
    if (el.closest('[aria-hidden="true"], .modal:not(.show), [hidden], .visually-hidden')) return false;
    if (el.classList.contains('visually-hidden')) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  const obscured = [];
  for (const el of els) {
    el.focus();
    el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
    const r = el.getBoundingClientRect();
    const left = Math.max(0, r.left), right = Math.min(window.innerWidth, r.right);
    const top = Math.max(0, r.top), bottom = Math.min(window.innerHeight, r.bottom);
    if (right <= left || bottom <= top) {
      obscured.push({ desc: `${el.tagName.toLowerCase()}#${el.id}`, reason: 'offscreen' });
      continue;
    }
    const pts = [
      [(left + right) / 2, (top + bottom) / 2],
      [left + (right - left) * 0.2, top + (bottom - top) * 0.2],
      [left + (right - left) * 0.8, top + (bottom - top) * 0.8],
      [left + (right - left) * 0.2, top + (bottom - top) * 0.8],
      [left + (right - left) * 0.8, top + (bottom - top) * 0.2],
    ];
    const anyVisible = pts.some(([x, y]) => {
      const hit = document.elementFromPoint(x, y);
      return hit && (hit === el || el.contains(hit) || hit.contains(el));
    });
    if (!anyVisible) {
      const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
      obscured.push({
        desc: `${el.tagName.toLowerCase()}#${el.id}.${(el.className || '').toString().slice(0, 30)}`,
        coveredBy: hit ? `${hit.tagName.toLowerCase()}#${hit.id}.${(hit.className || '').toString().slice(0, 30)}` : 'none',
      });
    }
  }
  return obscured;
}"""


def _route_handler(flask_client):
    def handle(route, request):
        url = urlsplit(request.url)
        asset = _VENDOR_ASSETS.get(request.url)
        if asset is not None:
            content_type, path = asset
            route.fulfill(
                status=200,
                content_type=content_type,
                headers={"Access-Control-Allow-Origin": "*"},
                body=path.read_bytes(),
            )
            return
        if f"{url.scheme}://{url.netloc}" != _ORIGIN:
            route.abort()
            return
        path = url.path + (f"?{url.query}" if url.query else "")
        with flask_client.open(
            path,
            method=request.method,
            data=request.post_data_buffer,
            headers={"Content-Type": request.headers.get("content-type", "")},
        ) as resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())
    return handle


def test_wcag22_target_size_and_focus_not_obscured(app, client, admin_client, admin_user, test_model, browser):
    """WCAG 2.5.8 (target size) and 2.4.11 (focus not obscured) across pages at desktop and phone sizes."""
    with app.app_context():
        model = db.session.get(ModelConfig, test_model["id"])
        model.needs_ack = True
        model.early_access = True
        model.notice = "Notice text"
        model.ack_message = "Ack text"
        project = make_project("wcag22-proj", owner_id=admin_user["id"], initials="WP")
        group = Group(name="wcag22-grp", active=True)
        db.session.add(group)
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=admin_user["id"], is_owner=True))
        conv = Conversation(entity_id=admin_user["id"], title="WCAG chat")
        db.session.add(conv)
        db.session.flush()
        db.session.add_all([
            Message(conversation_id=conv.id, role="user", content="Hello"),
            Message(conversation_id=conv.id, role="assistant", content="Hi there"),
        ])
        db.session.commit()
        proj_uuid, grp_uuid = project.uuid, group.uuid

    anon_client = app.test_client()
    device_body = _issue_device(anon_client)
    pages = [
        ("landing", anon_client, "/", None),
        ("chat", admin_client, "/chat", ".conv-remove-btn"),
        ("profile", admin_client, "/profile", None),
        ("usage", admin_client, "/usage", None),
        ("models", admin_client, "/models", "#model-list .model-row-toggle"),
        ("model-detail", admin_client, f"/models/{test_model['model_name']}", None),
        ("projects", admin_client, "/projects", "#project-tbody tr td a"),
        ("project-detail", admin_client, f"/projects/{proj_uuid}", None),
        ("groups", admin_client, "/groups", "#group-tbody tr td a"),
        ("group-detail", admin_client, f"/groups/{grp_uuid}", None),
        ("connect", admin_client, "/connect", None),
        ("help", admin_client, "/help/", None),
        ("admin-users", admin_client, "/admin/users", "#userTableBody tr td a"),
        ("admin-config", admin_client, "/admin/config", "#nav-models"),
        ("admin-audit", admin_client, "/admin/audit", None),
        ("oauth-device", admin_client, "/device", None),
        ("oauth-consent", admin_client, f"/device?code={device_body['user_code']}", None),
    ]

    for viewport in ({"width": 1280, "height": 800}, {"width": 375, "height": 667}):
        context = browser.new_context(viewport=viewport)
        try:
            for name, cli, url_path, wait_sel in pages:
                page = context.new_page()
                page.set_default_timeout(10_000)
                page.route("**/*", _route_handler(cli))
                page.goto(f"{_ORIGIN}{url_path}")
                page.add_style_tag(content=_BI_STUB_CSS)
                if wait_sel:
                    page.wait_for_selector(wait_sel, state="attached")
                if name == "chat" and viewport["width"] >= 768:
                    # Open the seeded conversation so per-message .copy-btn is measured too.
                    page.click(".conv-item")
                    page.wait_for_selector("#chat-messages .copy-btn")

                target_failures = page.evaluate(_WCAG22_TARGET_SIZE_JS)
                assert not target_failures, f"{name} ({viewport['width']}x{viewport['height']}): WCAG 2.5.8 target size failures: {target_failures}"

                focus_failures = page.evaluate(_WCAG22_FOCUS_OBSCURED_JS)
                assert not focus_failures, f"{name} ({viewport['width']}x{viewport['height']}): WCAG 2.4.11 focus obscured: {focus_failures}"
                page.close()
        finally:
            context.close()


def test_wcag22_device_code_paste_and_no_redundant_entry(client, auth_client, browser):
    """WCAG 3.3.8 & 3.3.7: /device allows pasting a code and submits straight to consent without re-entry."""
    body = _issue_device(client)
    code = body["user_code"]

    context = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.route("**/*", _route_handler(auth_client))
        page.goto(f"{_ORIGIN}/device")

        # Dispatch a real paste event on #code and verify nothing cancels it.
        pasted = page.evaluate("""code => {
            const input = document.getElementById('code');
            input.focus();
            const dt = new DataTransfer();
            dt.setData('text/plain', code);
            const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
            const allowed = input.dispatchEvent(ev);
            if (allowed) input.value = code;
            return { allowed, prevented: ev.defaultPrevented, value: input.value };
        }""", code)
        assert pasted == {"allowed": True, "prevented": False, "value": code}

        with page.expect_navigation():
            page.click('button[type="submit"]')
        assert f"/device?code={code}" in page.url
        assert code in page.inner_text("main")
        assert page.locator('input[name="code"]').count() == 0
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Additional WCAG 2.2 AA browser guards (preventing #797, #798, #799, #800, #801, #802)
# ---------------------------------------------------------------------------

_VISIBLE_FOCUS_CHECK_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  const st = getComputedStyle(el);
  const cls = typeof el.className === 'string' && el.className.trim()
    ? '.' + el.className.trim().split(/\\s+/).slice(0, 3).join('.')
    : '';
  return {
    desc: `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${cls} "${(el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 30)}"`,
    outlineStyle: st.outlineStyle,
    outlineWidth: parseFloat(st.outlineWidth) || 0,
    boxShadow: st.boxShadow,
    focusVisible: el.matches(':focus-visible'),
  };
}"""


def test_wcag22_visible_focus_indicator(app, admin_client, test_model, browser, monkeypatch):
    """WCAG 2.4.7 (#797): Real Tab navigation produces a visible focus ring on every focused control."""
    # Ensure the OAuth2 login button (.btn-login) renders on the landing page.
    monkeypatch.setattr(oauth, "provider", object(), raising=False)
    anon_client = app.test_client()

    context = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        for name, cli, path, required_selector in (
            ("landing", anon_client, "/", ".btn-login"),
            ("device", admin_client, "/device", "#code"),
            ("models", admin_client, "/models", ".model-stat"),
        ):
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.route("**/*", _route_handler(cli))
            page.goto(f"{_ORIGIN}{path}")
            page.add_style_tag(content=_BI_STUB_CSS)
            page.wait_for_selector(required_selector)

            # Snapshot unfocused boxShadow for every focusable element so we can
            # tell whether :focus-visible actually added a box-shadow ring.
            page.evaluate("""() => {
              document.querySelectorAll('a[href], button, input, select, textarea, [tabindex]').forEach(el => {
                el.dataset.unfocusedShadow = getComputedStyle(el).boxShadow;
              });
            }""")

            seen = set()
            missing_ring = []
            for _ in range(40):
                page.keyboard.press("Tab")
                info = page.evaluate(_VISIBLE_FOCUS_CHECK_JS)
                if info is None or info["desc"] in seen:
                    break
                seen.add(info["desc"])
                unfocused_shadow = page.evaluate("() => document.activeElement?.dataset?.unfocusedShadow || 'none'")
                has_outline = info["outlineStyle"] != "none" and info["outlineWidth"] > 0
                has_shadow_ring = info["boxShadow"] != "none" and info["boxShadow"] != unfocused_shadow
                if not (has_outline or has_shadow_ring):
                    missing_ring.append(info["desc"])

            assert seen, f"{name}: Tab did not focus any element"
            assert not missing_ring, f"{name}: WCAG 2.4.7 controls without visible focus ring on Tab: {missing_ring}"
            page.close()
    finally:
        context.close()


def _run_axe(page, run_only):
    """Inject vendored axe-core and return formatted violation strings."""
    page.add_script_tag(path=str(_AXE_JS))
    violations = page.evaluate(
        """async runOnly => {
            const res = await axe.run(document, { runOnly });
            return res.violations.map(v => ({
                id: v.id,
                impact: v.impact,
                help: v.help,
                targets: v.nodes.slice(0, 5).map(n => n.target.join(' ')),
            }));
        }""",
        run_only,
    )
    return [
        f"[{v['id']}] ({v['impact']}): {v['help']} -> {v['targets']}"
        for v in violations
    ]


def test_wcag22_axe_audit_pages(app, admin_client, admin_user, test_model, browser, monkeypatch):
    """WCAG 2.2 AA automated audit via axe-core across Lumen pages (covers #798, #800, #801)."""
    monkeypatch.setattr(oauth, "provider", object(), raising=False)
    now = utcnow()
    with app.app_context():
        # Seed active, expired, and revoked API keys so the Profile API Keys table
        # is checked in every visual state (#801).
        db.session.add_all([
            APIKey(
                entity_id=admin_user["id"], name="active-key",
                key_hash=hash_api_key("sk_" + "1" * 40), key_hint="sk_1111...1111",
                expires_at=now + timedelta(days=30),
            ),
            APIKey(
                entity_id=admin_user["id"], name="expired-key",
                key_hash=hash_api_key("sk_" + "2" * 40), key_hint="sk_2222...2222",
                expires_at=now - timedelta(days=1),
                revoked_at=now - timedelta(days=1),
            ),
            APIKey(
                entity_id=admin_user["id"], name="revoked-key",
                key_hash=hash_api_key("sk_" + "3" * 40), key_hint="sk_3333...3333",
                revoked_at=now - timedelta(hours=1),
            ),
        ])
        db.session.commit()

    anon_client = app.test_client()
    pages = [
        ("landing", anon_client, "/", None),
        ("chat", admin_client, "/chat", "#chat-input"),
        ("profile", admin_client, "/profile", "#key-tbody tr"),
        ("help", admin_client, "/help/", None),
        ("models", admin_client, "/models", "#model-list .model-row-toggle"),
        ("model-detail", admin_client, f"/models/{test_model['model_name']}", None),
        ("usage", admin_client, "/usage", None),
        ("projects", admin_client, "/projects", None),
        ("groups", admin_client, "/groups", None),
        ("connect", admin_client, "/connect", None),
        ("admin-users", admin_client, "/admin/users", "#userTableBody tr"),
        ("admin-config", admin_client, "/admin/config", "#nav-models"),
        ("admin-audit", admin_client, "/admin/audit", None),
        ("device", admin_client, "/device", None),
    ]
    wcag_tags = {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]}

    failures = {}
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        for name, cli, path, wait_sel in pages:
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.route("**/*", _route_handler(cli))
            page.goto(f"{_ORIGIN}{path}")
            page.add_style_tag(content=_BI_STUB_CSS)
            if wait_sel:
                page.wait_for_selector(wait_sel, state="attached")
            if name == "profile":
                # Also show revoked keys so their contrast is audited too (#801).
                cb = page.locator("#show-revoked-cb")
                if cb.count() and not cb.is_checked():
                    cb.check()
            violations = _run_axe(page, wcag_tags)
            if violations:
                failures[name] = violations
            page.close()
    finally:
        context.close()

    assert not failures, f"axe-core WCAG 2.2 AA violations: {failures}"


@pytest.mark.parametrize("theme_name", _THEMES)
def test_wcag22_axe_contrast_across_themes(app, admin_client, test_model, browser, monkeypatch, theme_name):
    """WCAG 1.4.3 (#801): Colour contrast meets AA on key pages in every theme."""
    monkeypatch.setattr(oauth, "provider", object(), raising=False)
    with _use_theme(app, theme_name):
        anon_client = app.test_client()
        failures = {}
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        try:
            for name, cli, path in (
                ("landing", anon_client, "/"),
                ("help", admin_client, "/help/"),
                ("profile", admin_client, "/profile"),
                ("models", admin_client, "/models"),
            ):
                page = context.new_page()
                page.set_default_timeout(10_000)
                page.route("**/*", _route_handler(cli))
                page.goto(f"{_ORIGIN}{path}")
                page.add_style_tag(content=_BI_STUB_CSS)
                violations = _run_axe(page, {"type": "rule", "values": ["color-contrast"]})
                if violations:
                    failures[name] = violations
                page.close()
        finally:
            context.close()
        assert not failures, f"[{theme_name}] WCAG 1.4.3 color-contrast violations: {failures}"


@pytest.mark.parametrize("viewport", [
    pytest.param({"width": 1280, "height": 720}, id="100pct-laptop-with-banner"),
    pytest.param({"width": 853, "height": 480}, id="150pct-zoom-with-banner"),
    pytest.param({"width": 640, "height": 400}, id="200pct-zoom-with-banner"),
])
def test_wcag22_chat_input_visible_with_zoom_and_announcement(app, auth_client, test_model, browser, monkeypatch, viewport):
    """WCAG 1.4.10 (#799): Chat message input and Send button stay reachable at 150%-200% zoom with a banner."""
    monkeypatch.setitem(app.config, "APP_ANNOUNCEMENT", "Scheduled maintenance tonight from 10pm to midnight.")
    context = browser.new_context(viewport=viewport)
    try:
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.route("**/*", _route_handler(auth_client))
        page.goto(f"{_ORIGIN}/chat")
        page.add_style_tag(content=_BI_STUB_CSS)
        page.wait_for_selector("#chat-input")

        status = page.evaluate("""() => {
          window.scrollTo(0, 0);
          const out = {};
          for (const id of ['chat-input', 'send-btn']) {
            const el = document.getElementById(id);
            const r = el.getBoundingClientRect();
            const visibleInViewport = r.width > 0 && r.height > 0
              && r.top >= 0 && r.left >= 0
              && r.bottom <= window.innerHeight + 1
              && r.right <= window.innerWidth + 1;
            const hit = document.elementFromPoint(
              Math.max(0, Math.min(window.innerWidth - 1, r.left + r.width / 2)),
              Math.max(0, Math.min(window.innerHeight - 1, r.top + r.height / 2))
            );
            const reachable = !!(hit && (hit === el || el.contains(hit) || hit.contains(el)));
            out[id] = {
              visibleInViewport,
              reachable,
              rect: { top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left), right: Math.round(r.right) },
              viewport: { w: window.innerWidth, h: window.innerHeight },
            };
          }
          return out;
        }""")
        for control_id, info in status.items():
            assert info["visibleInViewport"] and info["reachable"], (
                f"/chat at {viewport['width']}x{viewport['height']} with announcement banner: "
                f"#{control_id} is clipped or unreachable ({info})"
            )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", [
    pytest.param({"width": 1280, "height": 800}, id="desktop"),
    pytest.param({"width": 375, "height": 667}, id="phone"),
])
def test_wcag22_skip_link_visible_on_desktop_and_phone(app, auth_client, browser, viewport):
    """WCAG 2.4.1 (#802): Focusing the skip-to-main-content control shows a visible, in-viewport link."""
    anon_client = app.test_client()
    context = browser.new_context(viewport=viewport)
    try:
        for name, cli, path in (("landing", anon_client, "/"), ("models", auth_client, "/models")):
            page = context.new_page()
            page.set_default_timeout(10_000)
            page.route("**/*", _route_handler(cli))
            page.goto(f"{_ORIGIN}{path}")
            page.add_style_tag(content=_BI_STUB_CSS)

            found = None
            for _ in range(3):
                page.keyboard.press("Tab")
                info = page.evaluate("""() => {
                  let el = document.activeElement;
                  while (el && el.shadowRoot && el.shadowRoot.activeElement) {
                    el = el.shadowRoot.activeElement;
                  }
                  if (!el || el === document.body) return null;
                  const text = (el.getAttribute('aria-label') || el.textContent || '').trim();
                  const href = el.getAttribute('href') || '';
                  const isSkip = /skip/i.test(text) || href === '#main-content';
                  if (!isSkip) return null;
                  const st = getComputedStyle(el);
                  const r = el.getBoundingClientRect();
                  return {
                    text,
                    href,
                    opacity: parseFloat(st.opacity),
                    visibility: st.visibility,
                    rect: { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height },
                    viewport: { w: window.innerWidth, h: window.innerHeight },
                  };
                }""")
                if info is not None:
                    found = info
                    break

            assert found is not None, (
                f"{name} ({viewport['width']}x{viewport['height']}): "
                "no skip-to-main-content link/button reached within first 3 Tab stops"
            )
            r = found["rect"]
            vw, vh = found["viewport"]["w"], found["viewport"]["h"]
            assert found["text"], f"{name}: skip link has empty text ({found})"
            assert found["visibility"] == "visible" and found["opacity"] > 0, f"{name}: skip link not visible ({found})"
            assert r["width"] >= 24 and r["height"] >= 24, f"{name}: skip link too small ({found})"
            assert r["left"] >= 0 and r["top"] >= 0 and r["right"] <= vw and r["bottom"] <= vh, (
                f"{name} ({vw}x{vh}): skip link clipped outside viewport ({found})"
            )
            page.close()
    finally:
        context.close()
