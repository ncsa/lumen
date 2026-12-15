"""Run the admin audit log page in a real browser.

Every same-origin request is answered by the Flask test client and Bootstrap's JS
is served from the pinned copy, like test_models_access_browser.py.
"""
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.services.audit import ERASED_USER_TOKEN, user_ref
from lumen.services.erasure import get_or_create_ghost
from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN

EVIL = '<script>window.pwned = 1</script><img src=x onerror="window.pwned = 2">'


@pytest.fixture
def audit_page(app, admin_client, browser, admin_user, test_user):
    with app.app_context():
        user = db.session.get(Entity, test_user["id"])
        key = APIKey(entity_id=user.id, name=EVIL, key_hash="k" * 64)
        db.session.add(key)
        db.session.flush()
        ghost = get_or_create_ghost()
        rows = [
            (datetime(2026, 12, 1, 12), "user", "active: on → off", admin_user["id"], "user", str(user.uuid)),
            (datetime(2026, 12, 2, 12), "key", f'created normal key "{EVIL}" for {user_ref(user)}',
             user.id, "key", str(key.uuid)),
            (datetime(2026, 12, 3, 12), "group", f"owner: {ERASED_USER_TOKEN} → {user_ref(user)}",
             ghost.id, None, None),
            (datetime(2026, 12, 4, 12), "user", "a user was erased", None, "user", None),
        ]
        for created_at, category, message, actor, target_type, target_ref in rows:
            db.session.add(AuditLog(created_at=created_at, category=category, message=message,
                                    actor_entity_id=actor, target_type=target_type, target_ref=target_ref))
        db.session.commit()
        ids = {"user": str(user.uuid), "key": str(key.uuid)}

    requests = []
    # While hold["on"] is set, requests to hold["path"] wait in hold["routes"] until a test releases them.
    hold = {"on": False, "path": "/admin/api/audit", "routes": []}

    def fulfill(route, path, method):
        with admin_client.open(path, method=method) as resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

    def handle(route, request):
        url = urlsplit(request.url)
        if request.url == BOOTSTRAP_JS_URL:
            route.fulfill(status=200, content_type="application/javascript",
                          headers={"Access-Control-Allow-Origin": "*"}, body=BOOTSTRAP_JS.read_bytes())
            return
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()  # other CDN assets: keep the test hermetic
            return
        path = url.path + (f"?{url.query}" if url.query else "")
        if url.path == "/admin/api/audit":
            requests.append(parse_qs(url.query))
        if hold["on"] and url.path == hold["path"]:
            hold["routes"].append(lambda: fulfill(route, path, request.method))
            return
        fulfill(route, path, request.method)

    context = browser.new_context(timezone_id="America/Chicago", locale="en-US")
    page = context.new_page()
    page.set_default_timeout(10_000)
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    page.route("**/*", handle)
    page.goto(f"{ORIGIN}/admin/audit")
    page.wait_for_selector("#auditBody tr .badge")
    yield page, errors, requests, ids, hold
    context.close()


def _submit(page, selector="#auditFilters button[type=submit]"):
    """Click and wait for the audit log to load again."""
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click(selector)
    page.wait_for_load_state("networkidle")


def _rows(page):
    return page.locator("#auditBody tr")


def test_names_render_as_text_never_html(audit_page):
    page, errors, _, _, _ = audit_page
    row = _rows(page).nth(2)  # the key row, newest first
    assert EVIL in row.locator("td").nth(2).inner_text()
    assert EVIL in row.locator("td").nth(4).inner_text()
    assert page.locator("#auditBody script, #auditBody img").count() == 0
    assert page.evaluate("window.pwned") is None
    assert not errors


def test_tokens_and_actors_resolve(audit_page):
    page, errors, _, ids, _ = audit_page
    rows = _rows(page)
    assert rows.count() == 4
    # "a user was erased": System, and an erased user as target with no link.
    erased = rows.nth(0).locator("td")
    assert erased.nth(1).inner_text() == "System"
    assert erased.nth(2).inner_text() == "user Erased user"
    assert erased.nth(2).locator("a, button").count() == 0
    # The ghost actor and the [user:erased] token: "Erased user", no link; a live user links to the profile.
    ghost = rows.nth(1).locator("td")
    assert ghost.nth(1).inner_text() == "Erased user"
    assert ghost.nth(1).locator("a").count() == 0
    assert ghost.nth(4).inner_text() == "owner: Erased user → Test User"
    assert ghost.nth(4).locator("a").get_attribute("href") == f"/admin/users/{ids['user']}/profile"
    # The actor shows name and email.
    assert rows.nth(3).locator("td").nth(1).inner_text() == "Admin User\nadmin@example.com"
    # Times are shown in the browser's timezone.
    assert rows.nth(3).locator(".local-datetime").inner_text() == "12/01/2026, 06:00 AM"
    assert not errors


def test_time_header_flips_the_order(audit_page):
    page, errors, requests, _, _ = audit_page
    header = page.locator("#timeHeader")
    assert header.get_attribute("aria-sort") == "descending"
    header.click()
    page.wait_for_function("document.querySelector('#auditBody tr .badge').textContent === 'user'"
                           " && document.querySelector('#timeHeader').getAttribute('aria-sort') === 'ascending'")
    assert _rows(page).nth(0).locator("td").nth(4).inner_text() == "active: on → off"
    assert requests[-1]["order"] == ["asc"]
    assert "order=asc" in page.url
    header.press("Enter")
    page.wait_for_function("document.querySelector('#timeHeader').getAttribute('aria-sort') === 'descending'")
    assert not errors


def test_clicking_a_target_filters_by_it(audit_page):
    page, errors, requests, ids, _ = audit_page
    page.get_by_role("button", name="Show changes to user Test User").click()
    page.wait_for_function("document.querySelectorAll('#auditBody tr').length === 1")
    assert requests[-1]["target_type"] == ["user"] and requests[-1]["target"] == [ids["user"]]
    assert page.locator("#f-target-type").input_value() == "user"
    assert page.locator("#f-target").input_value() == "testuser@example.com"
    assert f"target={ids['user']}" in page.url
    assert page.locator("#rangeLabel").inner_text() == "Showing 1 to 1 of 1 entries"
    # Clear brings every row back.
    page.click("#f-clear")
    page.wait_for_function("document.querySelectorAll('#auditBody tr').length === 4")
    assert not errors


def test_filters_from_the_url_and_the_form(audit_page):
    page, errors, requests, ids, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?actor={ids['user']}&from=2026-12-02&to=2026-12-02")
    page.wait_for_function("document.querySelector('#f-actor').value === 'testuser@example.com'")
    assert _rows(page).count() == 1
    # The local day is sent as its UTC bounds (Chicago is UTC-6).
    assert requests[-1]["from"] == ["2026-12-02T06:00:00.000Z"]
    assert requests[-1]["to"] == ["2026-12-03T06:00:00.000Z"]
    assert page.locator("#f-actor-mode").input_value() == "user"

    # Text typed into a picker but never chosen is refused, not sent.
    sent = len(requests)
    page.fill("#f-involves", "nobody")
    page.click("#auditFilters button[type=submit]")
    assert page.locator("#f-error").is_visible()
    assert len(requests) == sent

    # Picking a user from the suggestions sets the filter.
    page.fill("#f-involves", "")
    page.locator("#f-involves").press_sequentially("test")
    page.locator("#f-involves-list li").first.click()
    page.select_option("#f-actor-mode", "system")
    page.fill("#f-from", "")
    page.fill("#f-to", "")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No entries found"
    assert requests[-1]["involves"] == [ids["user"]] and requests[-1]["actor"] == ["system"]
    assert not page.locator("#f-error").is_visible()

    page.select_option("#f-actor-mode", "")
    _submit(page)
    assert _rows(page).count() == 2
    assert not errors


def test_model_and_config_targets(audit_page):
    page, errors, requests, _, _ = audit_page
    page.select_option("#f-target-type", "config")
    assert page.locator("#f-target-label").inner_text() == "Config path prefix"
    assert page.locator("#f-model-box").is_hidden()
    page.fill("#f-target", "rate_limiting")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No entries found"
    assert requests[-1]["target"] == ["rate_limiting"]
    page.select_option("#f-target-type", "model")
    assert page.locator("#f-target-box").is_hidden()
    page.select_option("#f-category", "model")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No entries found"
    assert requests[-1]["target_type"] == ["model"] and requests[-1]["category"] == ["model"]
    assert not errors


def test_a_late_answer_never_replaces_newer_results(audit_page):
    """Responses that come back in reverse order: the table keeps the newest filter's rows."""
    page, errors, requests, _, hold = audit_page
    hold["on"] = True
    page.select_option("#f-category", "group")
    page.click("#auditFilters button[type=submit]")
    page.wait_for_function("window.location.search.includes('category=group')")
    hold["on"] = False
    page.select_option("#f-category", "key")
    with page.expect_response(lambda r: "category=key" in r.url):
        page.click("#auditFilters button[type=submit]")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 1 of 1 entries'")
    assert _rows(page).count() == 1
    assert _rows(page).nth(0).locator(".badge").inner_text() == "key"
    # Now the older (group) request answers.
    assert len(hold["routes"]) == 1 and requests[-2]["category"] == ["group"]
    with page.expect_response(lambda r: "category=group" in r.url):
        hold["routes"].pop()()
    # Give the late answer time to (wrongly) draw its group row.
    page.wait_for_timeout(500)
    assert _rows(page).count() == 1
    assert _rows(page).nth(0).locator(".badge").inner_text() == "key"
    assert page.locator("#rangeLabel").inner_text() == "Showing 1 to 1 of 1 entries"
    assert "category=key" in page.url and page.locator("#f-category").input_value() == "key"
    assert not errors


def test_a_page_past_the_last_says_so(audit_page):
    page, errors, *_ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?page=9999999999999999999")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent.startsWith('Page')")
    assert page.locator("#rangeLabel").inner_text() == "Page 10,000,000,000,000,000,000 is past the last of 4 entries"
    assert not errors


def _pick(page, field, text):
    """Type into a picker and choose its first suggestion."""
    page.fill(f"#f-{field}", "")
    page.locator(f"#f-{field}").press_sequentially(text)
    page.locator(f"#f-{field}-list.show li").first.click()


@pytest.mark.parametrize("edit", ["replace", "clear"])
def test_clicking_a_target_keeps_each_picker_with_its_label(audit_page, edit):
    """A pick or a clear that was never applied is dropped, not sent under the old label."""
    page, errors, requests, ids, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?involves={ids['user']}")
    page.wait_for_function("document.querySelector('#f-involves').value === 'testuser@example.com'")
    if edit == "replace":
        _pick(page, "involves", "admin")
        assert page.locator("#f-involves").input_value() == "admin@example.com"
    else:
        page.fill("#f-involves", "")
    with page.expect_response(lambda r: "target_type=key" in r.url):
        page.get_by_role("button", name=f"Show changes to key {EVIL}").click()
    # The control shows the user the request still filters by.
    assert requests[-1]["involves"] == [ids["user"]]
    assert page.locator("#f-involves").input_value() == "testuser@example.com"
    # Apply sends exactly what the controls show.
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#auditFilters button[type=submit]")
    assert requests[-1]["involves"] == [ids["user"]] and requests[-1]["target"] == [ids["key"]]
    assert not page.locator("#f-error").is_visible()

    # A pick that is applied through the form keeps its label through a target click too.
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#f-clear")
    _pick(page, "involves", "test")
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#auditFilters button[type=submit]")
    assert requests[-1]["involves"] == [ids["user"]] and "target" not in requests[-1]
    with page.expect_response(lambda r: "target_type=key" in r.url):
        page.get_by_role("button", name=f"Show changes to key {EVIL}").click()
    assert requests[-1]["involves"] == [ids["user"]]
    assert page.locator("#f-involves").input_value() == "testuser@example.com"
    assert not errors


def test_a_late_user_suggestion_is_never_offered_for_a_project(audit_page):
    """Suggestions are shown only for the current query and the current search endpoint."""
    page, errors, requests, ids, hold = audit_page
    hold.update(on=True, path="/admin/api/users/search")
    page.select_option("#f-target-type", "user")
    page.locator("#f-target").press_sequentially("test")
    page.wait_for_function("() => true")
    page.wait_for_timeout(400)  # past the debounce: the user search is now held
    assert len(hold["routes"]) == 1
    hold["on"] = False
    page.select_option("#f-target-type", "project")
    with page.expect_response(lambda r: "/admin/api/audit/targets?type=project" in r.url):
        page.locator("#f-target").press_sequentially("zz")
    # The user search answers late, with Test User.
    with page.expect_response(lambda r: "/admin/api/users/search" in r.url):
        hold["routes"].pop()()
    page.wait_for_timeout(300)
    assert page.locator("#f-target-list li").count() == 0
    assert page.locator("#f-target").get_attribute("aria-expanded") == "false"
    # Nothing was picked, so Apply refuses the text instead of sending the user as a project.
    sent = len(requests)
    page.click("#auditFilters button[type=submit]")
    assert page.locator("#f-error").is_visible() and len(requests) == sent
    assert not errors


def test_a_late_answer_for_an_older_query_is_dropped(audit_page):
    """Typing on while a search is pending: only the newest query's suggestions appear."""
    page, errors, _, _, hold = audit_page
    hold.update(on=True, path="/admin/api/users/search")
    page.locator("#f-involves").press_sequentially("te")
    page.wait_for_timeout(400)
    assert len(hold["routes"]) == 1
    hold["on"] = False
    with page.expect_response(lambda r: "q=admin" in r.url):
        page.fill("#f-involves", "admin")
    page.wait_for_function("document.querySelectorAll('#f-involves-list li').length === 1")
    with page.expect_response(lambda r: "q=te" in r.url):
        hold["routes"].pop()()
    page.wait_for_timeout(300)
    assert page.locator("#f-involves-list li").all_inner_texts() == ["Admin User admin@example.com"]
    assert not errors
