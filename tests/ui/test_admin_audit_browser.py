"""Run the admin audit log page in a real browser.

Every same-origin request is answered by the Flask test client and Bootstrap's JS
is served from the pinned copy, like test_models_access_browser.py.
"""
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.services.audit import ERASED_USER_TOKEN, record_audit, user_ref
from lumen.services.erasure import get_or_create_ghost
from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL, ORIGIN

EVIL = '<script>window.pwned = 1</script><img src=x onerror="window.pwned = 2">'


@pytest.fixture
def audit_page(app, admin_client, browser, admin_user, test_user):
    with app.app_context():
        admin = db.session.get(Entity, admin_user["id"])
        user = db.session.get(Entity, test_user["id"])
        key = APIKey(entity_id=user.id, name=EVIL, key_hash="k" * 64)
        group = Group(name="audit-group")
        db.session.add_all([key, group])
        db.session.flush()
        ghost = get_or_create_ghost()
        record_audit(user, "active", True, False, actor=admin, created_at=datetime(2026, 12, 1, 12))
        created = record_audit(key, "created", actor=user, created_at=datetime(2026, 12, 2, 12))
        record_audit(key, "owner", None, user_ref(user), part_of=created)
        record_audit(key, "key_type", None, "normal", part_of=created)
        record_audit(key, "label", None, EVIL, note="initial", part_of=created)
        record_audit(group, "owner", ERASED_USER_TOKEN, user_ref(user), actor=ghost,
                     created_at=datetime(2026, 12, 3, 12))
        record_audit("user", "erased", created_at=datetime(2026, 12, 4, 12))
        db.session.commit()
        ids = {"user": str(user.uuid), "key": str(key.uuid), "group": str(group.uuid)}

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
    page.wait_for_selector("#auditBody tr.audit-action")
    yield page, errors, requests, ids, hold
    context.close()


def _submit(page, selector="#auditFilters button[type=submit]"):
    """Click and wait for the audit log to load again."""
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click(selector)
    page.wait_for_load_state("networkidle")




def _actions(page):
    return page.locator("#auditBody tr.audit-action")


def _cells(row):
    """Toggle, Time, Who, Target, ID, Action."""
    return row.locator("td")


def _toggle(page, n=0):
    return _actions(page).nth(n).locator(".audit-toggle")


def test_names_and_values_render_as_text_never_html(audit_page):
    page, errors, _, _, _ = audit_page
    key_action = _actions(page).nth(2)  # newest first
    assert EVIL in _cells(key_action).nth(4).inner_text()
    _toggle(page, 2).click()
    label = page.locator("#auditBody tr.audit-child").nth(2)
    assert EVIL in label.inner_text()
    assert page.locator("#auditBody script, #auditBody img").count() == 0
    assert page.evaluate("window.pwned") is None
    assert not errors


def test_tokens_and_actors_resolve(audit_page):
    page, errors, _, ids, _ = audit_page
    actions = _actions(page)
    assert actions.count() == 4
    # "erased": System, and an erased user as its ID with no link.
    erased = _cells(actions.nth(0))
    assert erased.nth(2).inner_text() == "System"
    assert (erased.nth(3).inner_text(), erased.nth(4).inner_text(), erased.nth(5).inner_text()) == (
        "user", "Erased user", "User erased")
    assert erased.nth(4).locator("a, button").count() == 0
    # The ghost actor and the [user:erased] token: "Erased user", no link; a live user links to the profile.
    ghost = _cells(actions.nth(1))
    assert ghost.nth(2).inner_text() == "Erased user"
    assert ghost.nth(2).locator("a").count() == 0
    assert ghost.nth(4).locator("a").get_attribute("href") == f"/groups/{ids['group']}"
    assert ghost.nth(5).inner_text() == "Group owner changed"
    _toggle(page, 1).click()
    detail = page.locator("#auditBody tr.audit-detail-row")
    assert detail.count() == 1
    row = detail.locator("tr.audit-child").nth(0)
    assert row.locator("td").nth(1).inner_text() == "Erased user"
    assert row.locator("td").nth(1).locator("a").count() == 0
    assert row.locator("td").nth(2).inner_text() == "Test User"
    assert row.locator("td").nth(2).locator("a").get_attribute("href") == f"/admin/users/{ids['user']}/profile"
    # The actor shows name and email; expanding the last row closes the ghost row.
    assert _cells(actions.nth(3)).nth(2).inner_text() == "Admin User\nadmin@example.com"
    assert _cells(actions.nth(3)).nth(5).inner_text() == "User deactivated"
    _toggle(page, 3).click()
    assert detail.count() == 1
    row = detail.locator("tr.audit-child").nth(0)
    assert (row.locator("td").nth(1).inner_text(), row.locator("td").nth(2).inner_text()) == ("on", "off")
    # Times are shown in the browser's timezone.
    assert actions.nth(3).locator(".local-datetime").inner_text() == "12/01/2026, 06:00 AM"
    assert not errors


def test_only_one_item_open_by_row_triangle_and_keyboard(audit_page):
    page, errors, *_ = audit_page
    details = page.locator("#auditBody tr.audit-detail-row")
    assert details.count() == 0
    key_action = _actions(page).nth(2)
    assert "API key created" in _cells(key_action).nth(5).inner_text()
    assert "(3 changes)" in _cells(key_action).nth(5).inner_text()
    toggle = _toggle(page, 2)
    assert toggle.get_attribute("aria-expanded") == "false"

    # Clicking the triangle opens the key action and lists its 3 children.
    toggle.click()
    assert details.count() == 1
    assert toggle.get_attribute("aria-expanded") == "true"
    assert toggle.get_attribute("aria-controls") == details.get_attribute("id")
    children = details.locator("tr.audit-child")
    assert [children.nth(i).locator("td").nth(0).inner_text() for i in range(3)] == ["owner", "key_type", "label"]
    assert children.nth(0).locator("td").nth(2).inner_text() == "Test User"
    assert children.nth(2).locator("td").nth(3).inner_text() == "initial"
    # Unfiltered, nothing is marked.
    assert page.locator("#auditBody .audit-match, #auditBody .audit-dim").count() == 0
    # Detail cell carries the shading variable.
    assert details.locator("td.audit-detail-cell").evaluate(
        "e => getComputedStyle(e).getPropertyValue('--bs-table-bg').trim()") == "#f8f9fa"

    # Clicking another row opens it and closes the previously open row (only one open item).
    _cells(_actions(page).nth(0)).nth(5).click()
    assert details.count() == 1
    assert toggle.get_attribute("aria-expanded") == "false"
    assert _toggle(page, 0).get_attribute("aria-expanded") == "true"

    # Keyboard Enter and Space toggle the focused disclosure button.
    toggle.focus()
    toggle.press("Enter")
    assert details.count() == 1 and toggle.get_attribute("aria-expanded") == "true"
    assert _toggle(page, 0).get_attribute("aria-expanded") == "false"
    page.keyboard.press("Space")
    assert details.count() == 0 and toggle.get_attribute("aria-expanded") == "false"
    assert not errors


def test_time_header_flips_the_order(audit_page):
    page, errors, requests, _, _ = audit_page
    header = page.locator("#timeHeader")
    assert header.get_attribute("aria-sort") == "descending"
    header.click()
    page.wait_for_function("document.querySelector('#timeHeader').getAttribute('aria-sort') === 'ascending'"
                           " && document.querySelector('#auditBody tr.audit-action .audit-summary')"
                           ".textContent === 'User deactivated'")
    assert requests[-1]["order"] == ["asc"]
    assert "order=asc" in page.url
    assert "oldest action first" in page.locator("#auditTable caption").inner_text()
    header.press("Enter")
    page.wait_for_function("document.querySelector('#timeHeader').getAttribute('aria-sort') === 'descending'")
    assert not errors


def test_clicking_an_id_filters_by_it(audit_page):
    page, errors, requests, ids, _ = audit_page
    page.get_by_role("button", name="Show changes to user Test User").click()
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-action').length === 1")
    # Clicking the ID filter button does not toggle the row open.
    assert page.locator("#auditBody tr.audit-detail-row").count() == 0
    assert requests[-1]["target"] == ["user"] and requests[-1]["id"] == [ids["user"]]
    assert page.locator("#f-target").input_value() == "user"
    assert page.locator("#f-id").input_value() == "testuser@example.com"
    assert f"id={ids['user']}" in page.url
    assert page.locator("#rangeLabel").inner_text() == "Showing 1 to 1 of 1 actions"
    assert page.evaluate("document.activeElement.id") == "f-target"
    # Clear brings every action back.
    page.click("#f-clear")
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-action').length === 4")
    assert not errors


def test_clicking_a_key_filters_by_it_and_auto_expands_matching_change(audit_page):
    page, errors, requests, _, _ = audit_page
    _toggle(page, 2).click()
    with page.expect_response(lambda r: "key=key_type" in r.url):
        page.get_by_role("button", name="Show changes with key key_type").click()
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-action').length === 1")
    assert requests[-1]["key"] == ["key_type"]
    assert page.locator("#f-key").input_value() == "key_type"
    # The first matching action is auto-expanded, with the matching child marked and others receding.
    toggle = _toggle(page, 0)
    assert toggle.get_attribute("aria-expanded") == "true"
    children = page.locator("#auditBody tr.audit-child")
    assert children.count() == 3 and children.nth(0).is_visible()
    assert [children.nth(i).get_attribute("class") for i in range(3)] == [
        "audit-child audit-dim", "audit-child audit-match", "audit-child audit-dim"]
    assert children.nth(1).locator(".badge").inner_text() == "match"
    assert not errors


def test_find_expands_only_the_first_matching_action(audit_page):
    """When searching matches multiple actions (including sub-items), only the first expands."""
    page, errors, _, ids, _ = audit_page
    _pick(page, "involves", "test")
    _submit(page)
    # Matches 2 actions (ghost owner change, and key creation via its child owner row); only first opens.
    assert _actions(page).count() == 2
    assert page.locator("#auditBody tr.audit-detail-row").count() == 1
    assert _toggle(page, 0).get_attribute("aria-expanded") == "true"
    assert _toggle(page, 1).get_attribute("aria-expanded") == "false"

    # Searching via q for a child value auto-expands the action and marks the matching child.
    page.click("#f-clear")
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-detail-row').length === 0")
    page.fill("#f-q", "NORMAL")
    _submit(page)
    assert _actions(page).count() == 1
    assert page.locator("#auditBody tr.audit-detail-row").count() == 1
    assert page.locator("#auditBody tr.audit-child.audit-match").count() == 1
    assert "normal" in page.locator("#auditBody tr.audit-child.audit-match").inner_text()
    assert not errors


def test_a_key_naming_a_user_shows_the_name_and_filters_by_the_stored_key(audit_page, app, admin_user, test_user):
    page, errors, requests, ids, _ = audit_page
    with app.app_context():
        admin = db.session.get(Entity, admin_user["id"])
        group = db.session.execute(select(Group).where(Group.name == "audit-group")).scalar_one()
        user = db.session.get(Entity, test_user["id"])
        record_audit(group, "role " + user_ref(user), "member", "manager", actor=admin,
                     created_at=datetime(2026, 12, 5, 12))
        record_audit(group, "role " + ERASED_USER_TOKEN, "member", None, actor=admin,
                     created_at=datetime(2026, 12, 6, 12))
        db.session.commit()
    page.reload()
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-action').length === 6")
    # Expand the erased row (nth 0): erased user in key is plain text.
    _toggle(page, 0).click()
    erased = page.locator("#auditBody tr.audit-child td").nth(0)
    assert erased.locator(".audit-key").inner_text() == "role Erased user"
    assert erased.locator("a").count() == 0
    # Expand the live user row (nth 1): live user in key links to profile.
    _toggle(page, 1).click()
    live = page.locator("#auditBody tr.audit-child td").nth(0)
    assert live.locator(".audit-key").inner_text() == "role Test User"
    assert live.locator("a").get_attribute("href") == f"/admin/users/{ids['user']}/profile"
    # The filter sends the key as stored, token and all.
    stored = f"role [user:{ids['user']}]"
    with page.expect_response(lambda r: "key=role" in r.url):
        live.get_by_role("button", name="Show changes with key role Test User").click()
    page.wait_for_function("document.querySelectorAll('#auditBody tr.audit-action').length === 1")
    assert requests[-1]["key"] == [stored]
    assert page.locator("#f-key").input_value() == stored
    assert not errors


def test_filters_from_the_url_and_the_form(audit_page):
    page, errors, requests, ids, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?actor={ids['user']}&from=2026-12-02&to=2026-12-02")
    page.wait_for_function("document.querySelector('#f-actor').value === 'testuser@example.com'")
    assert _actions(page).count() == 1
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
    _pick(page, "involves", "test")
    page.select_option("#f-actor-mode", "system")
    page.fill("#f-from", "")
    page.fill("#f-to", "")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No actions found"
    assert requests[-1]["involves"] == [ids["user"]] and requests[-1]["actor"] == ["system"]
    assert not page.locator("#f-error").is_visible()

    page.select_option("#f-actor-mode", "")
    _submit(page)
    # The ghost's owner change names Test User, and so does a change inside the key's creation.
    assert _actions(page).count() == 2
    # Filters hold for one row: no single change both names Test User and contains "normal".
    page.fill("#f-q", "NORMAL")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No actions found"
    page.fill("#f-involves", "")
    _submit(page)
    assert _actions(page).count() == 1 and requests[-1]["q"] == ["NORMAL"] and "involves" not in requests[-1]
    assert not errors


def test_model_and_config_ids(audit_page):
    page, errors, requests, _, _ = audit_page
    page.select_option("#f-target", "user")
    assert page.locator("#f-id").get_attribute("role") == "combobox"
    page.select_option("#f-target", "config")
    assert page.locator("#f-id-label").inner_text() == "Config section"
    # Typed, not picked: a plain text box, not a combobox.
    assert page.locator("#f-id").evaluate("e => ['role', 'aria-autocomplete', 'aria-expanded', 'aria-controls']"
                                          ".filter(a => e.hasAttribute(a))") == []
    assert page.locator("#f-model-box").is_hidden()
    page.fill("#f-id", "rate_limiting")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No actions found"
    assert requests[-1]["target"] == ["config"] and requests[-1]["id"] == ["rate_limiting"]
    page.select_option("#f-target", "model")
    assert page.locator("#f-id-box").is_hidden()
    page.fill("#f-key", "input_cost_per_million")
    _submit(page)
    assert page.locator("#rangeLabel").inner_text() == "No actions found"
    assert requests[-1]["target"] == ["model"] and "id" not in requests[-1]
    assert requests[-1]["key"] == ["input_cost_per_million"]
    assert not errors


def test_a_late_answer_never_replaces_newer_results(audit_page):
    """Responses that come back in reverse order: the table keeps the newest filter's actions."""
    page, errors, requests, _, hold = audit_page
    hold["on"] = True
    page.select_option("#f-target", "group")
    page.click("#auditFilters button[type=submit]")
    page.wait_for_function("window.location.search.includes('target=group')")
    hold["on"] = False
    page.select_option("#f-target", "key")
    with page.expect_response(lambda r: "target=key" in r.url):
        page.click("#auditFilters button[type=submit]")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 1 of 1 actions'")
    assert _cells(_actions(page).nth(0)).nth(3).inner_text() == "key"
    # Now the older (group) request answers.
    assert len(hold["routes"]) == 1 and requests[-2]["target"] == ["group"]
    with page.expect_response(lambda r: "target=group" in r.url):
        hold["routes"].pop()()
    # Give the late answer time to (wrongly) draw its group action.
    page.wait_for_timeout(500)
    assert _actions(page).count() == 1
    assert _cells(_actions(page).nth(0)).nth(3).inner_text() == "key"
    assert page.locator("#rangeLabel").inner_text() == "Showing 1 to 1 of 1 actions"
    assert "target=key" in page.url and page.locator("#f-target").input_value() == "key"
    assert not errors


def test_a_page_past_the_last_says_so(audit_page):
    page, errors, *_ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?page=9999999999999999999")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent.startsWith('Page')")
    assert page.locator("#rangeLabel").inner_text() == "Page 10,000,000,000,000,000,000 is past the last of 4 actions"
    assert not errors


def test_a_date_that_is_not_a_plain_day_is_dropped_and_said_so(audit_page):
    page, errors, requests, _, _ = audit_page
    for key, value in (("from", "yesterday"), ("from", "2026-12-01T12:00:00Z"), ("from", "2026-02-31"),
                       ("to", "2026-13-01"), ("to", "2025-02-29")):
        page.goto(f"{ORIGIN}/admin/audit?{key}={value}")
        page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 4 of 4 actions'")
        assert key not in requests[-1] and f"{key}=" not in page.url
        assert page.locator("#f-error").inner_text() == "Ignored a date that is not a valid day in the form YYYY-MM-DD."
    assert not errors


def test_a_leap_day_is_a_day(audit_page):
    page, errors, requests, _, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?from=2028-02-29&to=2028-02-29")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'No actions found'")
    # The browser runs in Chicago: Feb 29 local is 06:00 UTC, and the day ends at Mar 1 06:00 UTC.
    assert requests[-1]["from"] == ["2028-02-29T06:00:00.000Z"]
    assert requests[-1]["to"] == ["2028-03-01T06:00:00.000Z"]
    assert "from=2028-02-29" in page.url and page.locator("#f-error").is_hidden()
    assert not errors


def test_dates_at_the_ends_of_the_calendar(audit_page):
    page, errors, requests, _, _ = audit_page
    # The day after 9999-12-31 is past what the server takes: there is no upper bound to send.
    page.goto(f"{ORIGIN}/admin/audit?to=9999-12-31")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 4 of 4 actions'")
    assert "to" not in requests[-1] and page.locator("#f-error").is_hidden()
    # A two-digit year is that year, not 19xx.
    page.goto(f"{ORIGIN}/admin/audit?from=0050-01-01")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 4 of 4 actions'")
    assert requests[-1]["from"][0].startswith("0050-01-01T")
    assert not errors


@pytest.fixture
def many_actions(app, audit_page):
    """26 more actions: 30 in all, two pages of 25."""
    with app.app_context():
        for n in range(26):
            record_audit(("config", "app"), f"app.setting_{n}", "a", "b", created_at=datetime(2026, 11, 1) + timedelta(hours=n))
        db.session.commit()
    return audit_page


def test_paging_past_the_last_page_and_back(many_actions):
    page, errors, requests, _, _ = many_actions
    page.goto(f"{ORIGIN}/admin/audit?page=5")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent.startsWith('Page 5')")
    pager = page.locator("#pagination")
    assert pager.get_by_role("button", name="Next page").is_disabled()
    assert pager.get_by_role("button", name="2").is_visible()
    # Back from past the last page lands on the last page, and focus stays on the table.
    with page.expect_response(lambda r: "page=2" in r.url):
        pager.get_by_role("button", name="Previous page").click()
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 26 to 30 of 30 actions'")
    assert page.evaluate("document.activeElement.id") == "auditTable"
    assert pager.get_by_role("button", name="Next page").is_disabled()
    page.goto(f"{ORIGIN}/admin/audit?page=-3")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 25 of 30 actions'")
    assert requests[-1]["page"] == ["1"]
    assert pager.get_by_role("button", name="Previous page").is_disabled()
    assert not errors


def test_past_the_last_page_of_a_single_page_log_leads_back_to_page_1(audit_page):
    page, errors, requests, ids, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?page=3&target=user&id={ids['user']}")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent.startsWith('Page 3')")
    pager = page.locator("#pagination")
    assert pager.get_by_role("button", name="Next page").is_disabled()
    with page.expect_response(lambda r: "page=1" in r.url):
        pager.get_by_role("button", name="1", exact=True).click()
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'Showing 1 to 1 of 1 actions'")
    assert requests[-1]["page"] == ["1"] and requests[-1]["id"] == [ids["user"]]
    assert "target=user" in page.url and page.locator("#f-target").input_value() == "user"
    assert page.evaluate("document.activeElement.id") == "auditTable"
    # Page 1 of one page needs no pagination.
    assert pager.locator("button").count() == 0
    assert not errors

def test_a_failed_load_is_announced_and_leaves_nothing_stale(many_actions):
    page, errors, _, _, _ = many_actions
    page.goto(f"{ORIGIN}/admin/audit")
    page.wait_for_selector("#pagination button")
    page.route("**/admin/api/audit?**", lambda route: route.fulfill(status=500, body="boom"))
    page.click("#auditFilters button[type=submit]")
    page.wait_for_selector("#loadError:not([hidden])")
    assert page.locator("#loadError").inner_text() == "Failed to load the audit log."
    assert page.locator("#loadError").get_attribute("role") == "alert"
    assert page.locator("#auditBody tr").count() == 0 and page.locator("#pagination button").count() == 0
    page.unroute("**/admin/api/audit?**")
    _submit(page)
    assert page.locator("#loadError").is_hidden()
    assert not errors


def test_a_bookmarked_model_that_is_gone_is_kept(audit_page):
    page, errors, requests, _, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?target=model&id=gone-model")
    page.wait_for_function("document.querySelector('#rangeLabel').textContent === 'No actions found'")
    assert page.locator("#f-model").input_value() == "gone-model"
    _submit(page)
    assert requests[-1]["target"] == ["model"] and requests[-1]["id"] == ["gone-model"]
    assert not errors


def test_the_id_can_be_copied(audit_page):
    page, errors, _, ids, _ = audit_page
    # The test origin is plain http, which has no Clipboard API: stand one in.
    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async t => { window.copied = t; }}})")
    page.get_by_role("button", name="Copy user ID of Test User").click()
    page.wait_for_function("document.querySelector('#copyStatus').textContent === 'ID copied to clipboard'")
    assert page.evaluate("window.copied") == ids["user"]
    # Sighted users see a check in place of the clipboard.
    copy = page.get_by_role("button", name="Copy user ID of Test User")
    assert copy.locator("i").get_attribute("class") == "bi bi-check2"
    page.wait_for_function("document.querySelector('[aria-label=\"Copy user ID of Test User\"] i').className"
                           " === 'bi bi-clipboard'")
    assert not errors


def _pick(page, field, text):
    """Type into a picker and choose its first suggestion."""
    page.fill(f"#f-{field}", "")
    page.locator(f"#f-{field}").press_sequentially(text)
    page.locator(f"#f-{field}-list.show li").first.click()


@pytest.mark.parametrize("edit", ["replace", "clear"])
def test_clicking_an_id_keeps_each_picker_with_its_label(audit_page, edit):
    """A pick or a clear that was never applied is dropped, not sent under the old label."""
    page, errors, requests, ids, _ = audit_page
    page.goto(f"{ORIGIN}/admin/audit?involves={ids['user']}")
    page.wait_for_function("document.querySelector('#f-involves').value === 'testuser@example.com'")
    if edit == "replace":
        _pick(page, "involves", "admin")
        assert page.locator("#f-involves").input_value() == "admin@example.com"
    else:
        page.fill("#f-involves", "")
    with page.expect_response(lambda r: "target=key" in r.url):
        page.get_by_role("button", name=f"Show changes to key {EVIL}").click()
    # The control shows the user the request still filters by.
    assert requests[-1]["involves"] == [ids["user"]]
    assert page.locator("#f-involves").input_value() == "testuser@example.com"
    # Apply sends exactly what the controls show.
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#auditFilters button[type=submit]")
    assert requests[-1]["involves"] == [ids["user"]] and requests[-1]["id"] == [ids["key"]]
    assert not page.locator("#f-error").is_visible()

    # A pick that is applied through the form keeps its label through an ID click too.
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#f-clear")
    _pick(page, "involves", "test")
    with page.expect_response(lambda r: "/admin/api/audit?" in r.url):
        page.click("#auditFilters button[type=submit]")
    assert requests[-1]["involves"] == [ids["user"]] and "id" not in requests[-1]
    with page.expect_response(lambda r: "target=key" in r.url):
        page.get_by_role("button", name=f"Show changes to key {EVIL}").click()
    assert requests[-1]["involves"] == [ids["user"]]
    assert page.locator("#f-involves").input_value() == "testuser@example.com"
    assert not errors


def test_a_late_user_suggestion_is_never_offered_for_a_project(audit_page):
    """Suggestions are shown only for the current query and the current search endpoint."""
    page, errors, requests, ids, hold = audit_page
    hold.update(on=True, path="/admin/api/users/search")
    page.select_option("#f-target", "user")
    page.locator("#f-id").press_sequentially("test")
    page.wait_for_timeout(400)  # past the debounce: the user search is now held
    assert len(hold["routes"]) == 1
    hold["on"] = False
    page.select_option("#f-target", "project")
    with page.expect_response(lambda r: "/admin/api/audit/targets?type=project" in r.url):
        page.locator("#f-id").press_sequentially("zz")
    # The user search answers late, with Test User.
    with page.expect_response(lambda r: "/admin/api/users/search" in r.url):
        hold["routes"].pop()()
    page.wait_for_timeout(300)
    assert page.locator("#f-id-list li").count() == 0
    assert page.locator("#f-id").get_attribute("aria-expanded") == "false"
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


def test_rows_stack_on_a_phone_with_a_bordered_indent(audit_page):
    page, errors, *_ = audit_page
    page.set_viewport_size({"width": 375, "height": 800})
    _toggle(page, 2).click()
    detail_cell = page.locator("#auditBody td.audit-detail-cell")
    style = detail_cell.evaluate("e => { const s = getComputedStyle(e);"
                                 " return [s.display, s.borderLeftStyle, s.borderLeftWidth]; }")
    assert style == ["block", "solid", "4px"]
    child = page.locator("#auditBody tr.audit-child").nth(0)
    # Each cell is labelled with its column; empty ones are left out.
    assert child.locator("td").nth(0).evaluate("e => getComputedStyle(e, '::before').content") == '"Key: "'
    assert child.locator("td").nth(3).is_hidden()
    # Clicking the toggle again closes it cleanly.
    _toggle(page, 2).click()
    assert detail_cell.count() == 0
    # The stacked table needs no sideways scrolling.
    assert page.evaluate("(t => t.scrollWidth <= t.clientWidth)(document.querySelector('.table-responsive'))")
    assert not errors


def test_a_phone_sorts_from_the_toolbar(audit_page):
    page, errors, requests, _, _ = audit_page
    page.set_viewport_size({"width": 375, "height": 800})
    # The header row is out of sight, so it is out of the tab order too.
    page.wait_for_function("document.querySelector('#timeHeader').tabIndex === -1")
    button = page.locator("#sortToggle")
    assert button.is_visible() and button.inner_text() == "Newest first"
    with page.expect_response(lambda r: "order=asc" in r.url):
        button.click()
    page.wait_for_function("document.querySelector('#sortToggle').textContent === 'Oldest first'")
    assert requests[-1]["order"] == ["asc"]
    page.set_viewport_size({"width": 1280, "height": 800})
    page.wait_for_function("document.querySelector('#timeHeader').tabIndex === 0")
    assert button.is_hidden()
    assert not errors
