"""Run the admin config editor's JavaScript in a real browser.

The editor renders and collects its forms client-side, so route tests that post
JSON directly cannot catch a collector that drops a setting. These tests load
/admin/config in headless Chromium, with every same-origin request answered by
the Flask test client (no live server), and drive the real save path.

The browser comes from the `browser` fixture in tests/ui/conftest.py.
"""
from urllib.parse import urlsplit

import pytest
import yaml

from lumen.extensions import is_valid_rate_limit
from tests.ui.test_accessibility import _run_all_checks
from tests.ui.test_key_tables import BOOTSTRAP_JS, BOOTSTRAP_JS_URL

ORIGIN = "http://lumen.test"

_CONFIG = """\
version: 3
app:
  name: Lumen
  secret_key: real-secret
api:
  prometheus:
    enabled: true
    token: real-prom-token
  monitoring:
    token: real-mon-token
"""


@pytest.fixture
def editor(app, admin_client, browser, tmp_path):
    """Open /admin/config on a tmp config.yaml; yield (page, config path, posted payloads)."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(_CONFIG)
    original = app.config["CONFIG_YAML"]
    app.config["CONFIG_YAML"] = str(cfg)
    posted = []

    def handle(route, request):
        url = urlsplit(request.url)
        if request.url == BOOTSTRAP_JS_URL:
            # The save confirmations are Bootstrap modals; serve the pinned copy (with CORS, for its integrity check).
            route.fulfill(status=200, content_type="application/javascript",
                          headers={"Access-Control-Allow-Origin": "*"}, body=BOOTSTRAP_JS.read_bytes())
            return
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()  # other CDN assets: keep the test hermetic
            return
        path = url.path + (f"?{url.query}" if url.query else "")
        if request.method == "POST":
            posted.append(request.post_data_json)
            resp = admin_client.post(path, json=request.post_data_json)
        else:
            resp = admin_client.get(path)
        # Close the response: a static file stays open until it is.
        with resp:
            route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())

    page = browser.new_page()
    page.set_default_timeout(10_000)
    page.route("**/*", handle)
    try:
        yield page, cfg, posted
    finally:
        page.close()
        app.config["CONFIG_YAML"] = original


KEY_TTL_FIELDS = {
    "max_ttl": "#keys-max-ttl",
    "max_admin_ttl": "#keys-max-admin-ttl",
    "max_monitor_ttl": "#keys-max-monitor-ttl",
    "default_ttl": "#keys-default-ttl",
}


def _open_api_section(page):
    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-api")
    page.wait_for_selector("#keys-max-ttl")


def _write_keys(cfg, keys):
    data = yaml.safe_load(cfg.read_text())
    data["api"]["keys"] = keys
    cfg.write_text(yaml.safe_dump(data))


def _save(page):
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")


def test_editor_saves_key_ttls_with_other_api_settings(editor):
    page, cfg, posted = editor
    _open_api_section(page)
    _run_all_checks(page.content().encode(), "/admin/config (API section)")
    # api.monitoring.token is deprecated: the label says so, but the field stays editable.
    assert "deprecated, removed in 2.7: use a monitoring key" in page.inner_text("label[for='mon-tok']")
    assert page.is_editable("#mon-tok")

    values = {"max_ttl": "90d", "max_admin_ttl": "1d", "max_monitor_ttl": "0", "default_ttl": "30d"}
    for key, sel in KEY_TTL_FIELDS.items():
        page.fill(sel, values[key])
    _save(page)

    assert len(posted) == 1
    assert posted[0]["api"]["keys"] == values
    saved = yaml.safe_load(cfg.read_text())["api"]
    assert saved == {
        "keys": values,
        "prometheus": {"enabled": True, "token": "real-prom-token"},
        "monitoring": {"token": "real-mon-token"},
    }


def test_editor_round_trips_opentelemetry_with_masked_headers(editor):
    page, cfg, posted = editor
    data = yaml.safe_load(cfg.read_text())
    headers = {"Authorization": "Bearer otel-test-value"}
    data["api"]["opentelemetry"] = {"enabled": "false", "headers": headers}
    cfg.write_text(yaml.safe_dump(data))
    _open_api_section(page)
    assert not page.is_checked("#otel-on")
    page.check("#otel-on")
    endpoint = "http://collector:4318/v1/metrics?tenant=demo"
    page.fill("#otel-endpoint", endpoint)
    page.fill("#otel-interval", "15")
    _save(page)

    assert posted[0]["api"]["opentelemetry"]["headers"] == "********"
    saved = yaml.safe_load(cfg.read_text())["api"]
    assert saved["opentelemetry"] == {
        "enabled": True, "endpoint": endpoint, "interval_seconds": 15, "headers": headers,
    }
    assert saved["prometheus"] == data["api"]["prometheus"]
    for key in ("enabled", "endpoint", "interval_seconds"):
        assert f"api.opentelemetry.{key}" in page.inner_text("#restart-fields")

    _open_api_section(page)
    assert page.is_checked("#otel-on")
    assert page.input_value("#otel-endpoint") == endpoint
    assert page.input_value("#otel-interval") == "15"
    page.uncheck("#otel-on")
    _save(page)
    disabled = yaml.safe_load(cfg.read_text())["api"]["opentelemetry"]
    assert disabled["enabled"] is False
    assert disabled["headers"] == headers


@pytest.mark.parametrize("api", [
    {
        "prometheus": {"enabled": False, "token": "", "multiproc_dir": ""},
        "opentelemetry": {"enabled": False, "endpoint": "", "interval_seconds": 30, "headers": {}},
        "monitoring": {"token": ""},
    },
    {"prometheus": {"enabled": False}, "opentelemetry": {"enabled": False, "interval_seconds": 30}},
], ids=["example", "helm"])
def test_editor_keeps_disabled_opentelemetry_defaults(editor, api):
    """Saving another setting keeps the shipped metrics defaults without a restart warning."""
    page, cfg, posted = editor
    app = {"debug": False, "diagnostics": True}
    cfg.write_text(yaml.safe_dump({"version": 3, "app": app, "api": api}))
    _open_api_section(page)
    assert page.get_attribute("#otel-interval", "min") == "1"
    page.fill("#keys-max-ttl", "30d")
    _save(page)

    expected = {**api, "keys": {"max_ttl": "30d"}}
    assert posted[0]["api"] == expected
    assert yaml.safe_load(cfg.read_text()) == {"version": 3, "app": app, "api": expected}
    # CDN styles are blocked in this browser. Check the class that hides the banner.
    assert "d-none" in page.get_attribute("#restart-banner", "class")
    assert not page.inner_text("#restart-fields").strip()


def test_editor_keeps_app_edits_when_navigating_to_api(editor):
    page, cfg, _ = editor
    page.goto(f"{ORIGIN}/admin/config")
    page.select_option("#log-level", "debug")
    page.click("#nav-api")
    _save(page)
    assert yaml.safe_load(cfg.read_text())["app"]["logs"]["level"] == "debug"
    assert "app.logs.level" in page.inner_text("#restart-fields")


def test_editor_requires_otel_interval_of_at_least_one_second(editor):
    page, cfg, posted = editor
    _open_api_section(page)
    for invalid in ("0", "0.5"):
        page.fill("#otel-interval", invalid)
        assert not page.locator("#otel-interval").evaluate("el => el.checkValidity()")
        page.click("#btn-save")
        assert posted == []
    page.fill("#otel-interval", "1")
    _save(page)
    assert yaml.safe_load(cfg.read_text())["api"]["opentelemetry"] == {"interval_seconds": 1}


def test_editor_key_ttls_round_trip(editor):
    """Loaded values fill their fields and are saved back unchanged."""
    page, cfg, posted = editor
    keys = {"max_ttl": "8w", "max_admin_ttl": "12h", "max_monitor_ttl": "30d", "default_ttl": "0"}
    _write_keys(cfg, keys)
    _open_api_section(page)

    for key, sel in KEY_TTL_FIELDS.items():
        assert page.input_value(sel) == keys[key]
    _save(page)

    assert posted[0]["api"]["keys"] == keys
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == keys


def test_editor_key_ttl_placeholders(editor):
    page, cfg, posted = editor
    _open_api_section(page)
    assert page.get_attribute("#keys-max-admin-ttl", "placeholder") == "7d"
    assert page.get_attribute("#keys-max-monitor-ttl", "placeholder") == "0"


def _add_keys(app, entity_id, key_type, *expires_in_days):
    """Live keys of ``key_type`` expiring in each given number of days (None = never)."""
    from datetime import timedelta

    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    from lumen.timeutils import utcnow

    with app.app_context():
        for i, days in enumerate(expires_in_days):
            name = f"{key_type}-{i}-{days}"
            db.session.add(APIKey(entity_id=entity_id, name=name, key_hash=name.ljust(64, "0"), key_type=key_type,
                                  expires_at=None if days is None else utcnow() + timedelta(days=days)))
        db.session.commit()


def _click_save_expecting_clamp_confirmation(page):
    page.click("#btn-save")
    page.wait_for_selector("#key-clamp-modal.show")
    return page.inner_text("#key-clamp-list").splitlines()


def test_editor_confirms_a_max_ttl_that_shortens_keys_then_saves(app, editor, admin_user):
    page, cfg, posted = editor
    _write_keys(cfg, {"max_ttl": "0", "max_monitor_ttl": "8w"})
    _add_keys(app, admin_user["id"], "normal", None, None, 60, 3)
    _add_keys(app, admin_user["id"], "admin", None, 6)
    _add_keys(app, admin_user["id"], "monitoring", None)
    _open_api_section(page)

    page.fill("#keys-max-ttl", "30d")
    page.fill("#keys-max-admin-ttl", "1d")
    page.fill("#keys-max-monitor-ttl", "4w")
    lines = _click_save_expecting_clamp_confirmation(page)
    _run_all_checks(page.content().encode(), "/admin/config (key clamp confirmation)")
    assert lines == [
        "Max key TTL: no limit → 30d shortens 3 keys",
        "Max admin key TTL: 7d → 1d shortens 2 keys",
        "Max monitoring key TTL: 8w → 4w shortens 1 key",
    ]
    assert posted == []

    page.click("#btn-confirm-key-clamp")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")
    expected = {"max_ttl": "30d", "max_admin_ttl": "1d", "max_monitor_ttl": "4w"}
    assert [p["api"]["keys"] for p in posted] == [expected]
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == expected


def test_editor_cancel_on_clamp_confirmation_saves_nothing(app, editor, admin_user):
    page, cfg, posted = editor
    _write_keys(cfg, {"max_ttl": "90d"})
    before = cfg.read_text()
    _add_keys(app, admin_user["id"], "normal", None)
    _open_api_section(page)

    page.fill("#keys-max-ttl", "")
    page.fill("#keys-max-ttl", "1w")
    assert _click_save_expecting_clamp_confirmation(page) == ["Max key TTL: 90d → 1w shortens 1 key"]
    page.click("#key-clamp-modal .modal-footer >> text=Cancel")
    page.wait_for_selector("#key-clamp-modal", state="hidden")

    assert posted == []
    assert cfg.read_text() == before


def test_editor_never_posts_an_edit_made_while_the_key_count_is_pending(app, editor, admin_client, admin_user):
    """An edit made while the count for the clicked save is in flight is neither counted nor saved.

    Save 90d (shortens nothing), then change the field to 1h and leave the section, which
    collects the edit, before the count answers: the save must still write 90d, and 1h
    must stay an unsaved change that its own save confirms.
    """
    page, cfg, posted = editor
    _add_keys(app, admin_user["id"], "normal", 30)
    _open_api_section(page)
    held = []
    page.route("**/admin/api/config/key-clamp-count*", lambda route, request: held.append((route, request)))

    page.fill("#keys-max-ttl", "90d")
    page.click("#btn-save")
    for _ in range(200):
        if held:
            break
        page.wait_for_timeout(50)
    (route, request), = held
    assert page.is_disabled("#btn-save")  # one save at a time
    page.fill("#keys-max-ttl", "1h")
    page.click("#nav-app")  # leaving the section collects the 1h edit into the editor's state

    url = urlsplit(request.url)
    with admin_client.get(f"{url.path}?{url.query}") as resp:
        assert resp.get_json() == {"max_ttl": 0}
        route.fulfill(status=resp.status_code, content_type=resp.content_type, body=resp.get_data())
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")
    assert "show" not in page.get_attribute("#key-clamp-modal", "class")
    assert [p["api"]["keys"] for p in posted] == [{"max_ttl": "90d"}]
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == {"max_ttl": "90d"}

    # The 1h edit is still pending, and saving it asks first, from the saved 90d.
    page.unroute("**/admin/api/config/key-clamp-count*")
    page.click("#nav-api")
    assert page.input_value("#keys-max-ttl") == "1h"
    assert _click_save_expecting_clamp_confirmation(page) == ["Max key TTL: 90d → 1h shortens 1 key"]
    page.click("#key-clamp-modal .modal-footer >> text=Cancel")
    page.wait_for_selector("#key-clamp-modal", state="hidden")
    assert len(posted) == 1
    assert not page.is_disabled("#btn-save")


def test_editor_removed_fields_then_clamp_confirmation_saves_the_clicked_config(app, editor, admin_user):
    """Both confirmations in a row act on the config as it was when Save was clicked."""
    page, cfg, posted = editor
    _add_keys(app, admin_user["id"], "normal", None)
    _open_api_section(page)
    # A top-level key the loaded config had and the edited one lost: the save lists it as removed.
    page.evaluate("state.original.unknown_section = {x: 1}")

    page.fill("#keys-max-ttl", "30d")
    page.click("#btn-save")
    page.wait_for_selector("#removed-fields-modal.show")
    page.click("#btn-confirm-save")
    page.wait_for_selector("#key-clamp-modal.show")
    assert page.inner_text("#key-clamp-list") == "Max key TTL: no limit → 30d shortens 1 key"
    page.click("#btn-confirm-key-clamp")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")
    assert len(posted) == 1
    assert posted[0]["api"]["keys"] == {"max_ttl": "30d"}
    assert "unknown_section" not in posted[0]
    assert not page.is_disabled("#btn-save")


@pytest.mark.parametrize("edits", [
    {"#keys-max-ttl": "90d"},                              # lowered, but no key lives longer
    {"#keys-default-ttl": "1d"},                           # not a maximum
    {"#keys-max-ttl": "0", "#keys-max-admin-ttl": "0"},    # raised to no limit
])
def test_editor_saves_without_confirmation_when_no_key_shortens(app, editor, admin_user, edits):
    page, cfg, posted = editor
    _write_keys(cfg, {"max_ttl": "52w"})
    _add_keys(app, admin_user["id"], "normal", 30)
    _add_keys(app, admin_user["id"], "admin", 3)
    _open_api_section(page)

    for sel, value in edits.items():
        page.fill(sel, value)
    _save(page)

    assert len(posted) == 1
    assert "show" not in page.get_attribute("#key-clamp-modal", "class")


@pytest.mark.parametrize("edit", [None, "12h"])
def test_editor_migrates_legacy_ttl_to_max_ttl(editor, edit):
    page, cfg, posted = editor
    _write_keys(cfg, {"ttl": "30d", "default_ttl": "7d"})
    _open_api_section(page)

    assert page.input_value("#keys-max-ttl") == "30d"
    if edit is not None:
        page.fill("#keys-max-ttl", edit)
    _save(page)

    expected = {"max_ttl": edit or "30d", "default_ttl": "7d"}
    assert posted[0]["api"]["keys"] == expected
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == expected


def test_editor_max_ttl_wins_over_legacy_ttl(editor):
    page, cfg, posted = editor
    _write_keys(cfg, {"ttl": "8w", "max_ttl": "30d"})
    _open_api_section(page)

    assert page.input_value("#keys-max-ttl") == "30d"
    _save(page)

    assert posted[0]["api"]["keys"] == {"max_ttl": "30d"}


def test_editor_untouched_save_keeps_null_max_ttl_uncapped(editor):
    """A present-but-null max_ttl makes the server ignore ttl (no cap); saving must not turn ttl into a cap."""
    from lumen.services.config_watcher import _key_max_ttl

    page, cfg, posted = editor
    keys = {"max_ttl": None, "ttl": "30d", "default_ttl": "7d"}
    assert _key_max_ttl(keys) == 0
    _write_keys(cfg, keys)
    _open_api_section(page)

    assert page.input_value("#keys-max-ttl") == ""
    _save(page)

    expected = {"default_ttl": "7d"}
    assert posted[0]["api"]["keys"] == expected
    saved = yaml.safe_load(cfg.read_text())["api"]["keys"]
    assert saved == expected
    assert _key_max_ttl(saved) == 0


@pytest.mark.parametrize("scalar", ["30d", 5, True, ["30d"]])
def test_editor_repairs_non_mapping_api_keys(editor, scalar):
    """The server reads a non-mapping api.keys as empty; the editor must render and save over it."""
    page, cfg, posted = editor
    _write_keys(cfg, scalar)
    _open_api_section(page)

    for sel in KEY_TTL_FIELDS.values():
        assert page.input_value(sel) == ""
    page.fill("#keys-max-ttl", "12h")
    _save(page)

    assert posted[0]["api"]["keys"] == {"max_ttl": "12h"}
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == {"max_ttl": "12h"}


def test_editor_does_not_write_blank_key_ttls(editor):
    page, cfg, posted = editor
    _write_keys(cfg, {"max_ttl": "30d", "max_admin_ttl": "1d", "default_ttl": "7d", "future_key": "kept"})
    _open_api_section(page)

    page.fill("#keys-max-admin-ttl", "")
    page.fill("#keys-default-ttl", "  ")
    _save(page)

    expected = {"max_ttl": "30d", "future_key": "kept"}
    assert posted[0]["api"]["keys"] == expected
    assert yaml.safe_load(cfg.read_text())["api"]["keys"] == expected


def test_editor_drops_api_keys_when_every_field_is_blank(editor):
    page, cfg, posted = editor
    _write_keys(cfg, {"ttl": "30d"})
    _open_api_section(page)

    page.fill("#keys-max-ttl", "")
    _save(page)

    assert "keys" not in posted[0]["api"]
    assert "keys" not in yaml.safe_load(cfg.read_text())["api"]


@pytest.mark.parametrize("key", list(KEY_TTL_FIELDS))
def test_editor_refuses_to_save_malformed_key_ttl(editor, key):
    page, cfg, posted = editor
    _open_api_section(page)
    sel = KEY_TTL_FIELDS[key]

    page.fill(sel, "abc")
    assert page.get_attribute(sel, "aria-invalid") == "true"
    assert "12h, 30d or 8w" in page.text_content(f"{sel}-err")
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=API Keys")

    assert posted == []
    assert cfg.read_text() == _CONFIG

    page.fill(sel, "30d")
    assert page.get_attribute(sel, "aria-invalid") == "false"
    assert page.text_content(f"{sel}-err") == ""


MODELS_CONFIG = """\
version: 3
app:
  name: Lumen
  secret_key: real-secret
models:
  - name: cached-model
    input_cost_per_million: 1
    output_cost_per_million: 2
    cached_input_cost_per_million: 0.1
    endpoints:
      - url: https://api.example.com/v1
        api_key: sk-real
"""


def test_editor_saves_cached_input_price(editor):
    """The Cached Input Cost box collects into the payload; blank removes the key."""
    page, cfg, posted = editor
    cfg.write_text(MODELS_CONFIG)

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-sel")
    page.wait_for_selector("#mdl-cached-in-cost")

    # Pre-filled from config; subtext explains the input-price fallback.
    assert page.input_value("#mdl-cached-in-cost") == "0.1"
    label = page.text_content("label[for='mdl-cached-in-cost']")
    assert "Cached Input Cost / 1M tokens ($)" in label
    assert "defaults to input price when unset" in label
    # An unset write rate is billed at 0, and its hint says only that.
    write_label = page.text_content("label[for='mdl-cached-write-cost']")
    assert "Cache Write Cost / 1M tokens ($)" in write_label
    assert "defaults to 0 when unset" in write_label
    assert "input price" not in write_label

    # Blank it out: the collector drops the key so the app falls back to input price.
    page.fill("#mdl-cached-in-cost", "")
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")

    assert len(posted) == 1
    assert "cached_input_cost_per_million" not in posted[0]["models"][0]
    saved = yaml.safe_load(cfg.read_text())
    assert "cached_input_cost_per_million" not in saved["models"][0]

    # Set a value: it reaches both the payload and config.yaml.
    page.fill("#mdl-cached-in-cost", "0.05")
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")

    assert len(posted) == 2
    assert posted[1]["models"][0]["cached_input_cost_per_million"] == 0.05
    saved = yaml.safe_load(cfg.read_text())
    assert saved["models"][0]["cached_input_cost_per_million"] == 0.05


EMBEDDING_CONFIG = """\
version: 3
app:
  name: Lumen
  secret_key: real-secret
models:
  - name: embed-model
    input_cost_per_million: 0.1
    output_cost_per_million: 0
    input_modalities: {input}
    output_modalities: {output}
    endpoints:
      - url: https://api.example.com/v1
        api_key: sk-real
"""


def test_editor_keeps_the_embedding_marker(editor):
    """A marked model shows the embedding box ticked and saves as ["embedding"]."""
    page, cfg, posted = editor
    cfg.write_text(EMBEDDING_CONFIG.format(input="[text]", output="[embedding]"))

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-out-embedding")
    assert page.is_checked("#mdl-out-embedding")
    assert not page.is_checked("#mdl-out-text")

    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")

    assert posted[0]["models"][0]["output_modalities"] == ["embedding"]
    assert yaml.safe_load(cfg.read_text())["models"][0]["output_modalities"] == ["embedding"]


@pytest.mark.parametrize("inp", ["[text]", "[text, image]"])
def test_editor_leaves_an_empty_output_unknown(editor, inp):
    """An empty output list is ambiguous (models.dev sync writes it for chat
    models too), so the editor does not tick embedding for it, text-only included."""
    page, cfg, posted = editor
    cfg.write_text(EMBEDDING_CONFIG.format(input=inp, output="[]"))

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-out-embedding")
    assert not page.is_checked("#mdl-out-embedding")
    assert not page.is_checked("#mdl-out-text")


def test_editor_marks_a_model_as_embedding(editor):
    """Ticking the embedding box by hand marks a model as an embedding model."""
    page, cfg, posted = editor
    cfg.write_text(MODELS_CONFIG)

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-out-embedding")
    assert not page.is_checked("#mdl-out-embedding")
    page.check("#mdl-out-embedding")
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")

    assert yaml.safe_load(cfg.read_text())["models"][0]["output_modalities"] == ["embedding"]


@pytest.mark.parametrize("modality", ["embedding", "decision"])
def test_editor_locks_output_cost_for_input_only_models(editor, modality):
    """Ticking embedding or decision sets Output Cost to 0 and makes it read-only,
    with a hint; unticking makes it editable again; saving writes an output price
    of 0 and the marker."""
    page, cfg, posted = editor
    cfg.write_text(MODELS_CONFIG)
    box = f"#mdl-out-{modality}"

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector(box)
    assert page.input_value("#mdl-out-cost") == "2"
    assert page.is_editable("#mdl-out-cost")
    assert not page.is_visible("#mdl-out-cost-hint")

    page.check(box)
    assert page.input_value("#mdl-out-cost") == "0"
    assert not page.is_editable("#mdl-out-cost")
    assert page.is_visible("#mdl-out-cost-hint")
    assert page.text_content("#mdl-out-cost-hint").strip() == "embedding and decision models have no output tokens"
    assert page.get_attribute("#mdl-out-cost", "aria-describedby") == "mdl-out-cost-hint"

    page.uncheck(box)
    assert page.is_editable("#mdl-out-cost")
    assert not page.is_visible("#mdl-out-cost-hint")
    assert page.get_attribute("#mdl-out-cost", "aria-describedby") is None

    page.check(box)
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")
    assert posted[0]["models"][0]["output_cost_per_million"] == 0
    saved = yaml.safe_load(cfg.read_text())["models"][0]
    assert saved["output_cost_per_million"] == 0
    assert modality in saved["output_modalities"]


def test_editor_locks_output_cost_of_a_loaded_embedding_model(editor):
    """A model already marked as embedding renders with Output Cost locked at 0."""
    page, cfg, posted = editor
    cfg.write_text(EMBEDDING_CONFIG.format(input="[text]", output="[embedding]").replace(
        "output_cost_per_million: 0", "output_cost_per_million: 2"))

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-out-embedding")
    assert page.input_value("#mdl-out-cost") == "0"
    assert not page.is_editable("#mdl-out-cost")
    assert page.is_visible("#mdl-out-cost-hint")


def test_editor_output_cost_stays_read_only_with_automatic_price(editor):
    """With Automatic price on, unticking embedding leaves Output Cost read-only,
    and unticking Automatic price while embedding is ticked keeps it locked too."""
    page, cfg, posted = editor
    cfg.write_text(MODELS_CONFIG.replace("    output_cost_per_million: 2\n",
                                         "    output_cost_per_million: 2\n    auto_price: true\n"))

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-out-embedding")
    assert page.is_checked("#mdl-autoprice")
    assert not page.is_editable("#mdl-out-cost")

    page.check("#mdl-out-embedding")
    assert not page.is_editable("#mdl-out-cost")
    page.uncheck("#mdl-autoprice")
    assert not page.is_editable("#mdl-out-cost")
    assert page.is_editable("#mdl-in-cost")
    page.check("#mdl-autoprice")
    page.uncheck("#mdl-out-embedding")
    assert not page.is_editable("#mdl-out-cost")
    page.uncheck("#mdl-autoprice")
    assert page.is_editable("#mdl-out-cost")


def test_editor_key_ttls_read_only_when_editor_disabled(app, editor):
    page, cfg, posted = editor
    original = app.config.get("CONFIG_EDITOR", True)
    app.config["CONFIG_EDITOR"] = False
    try:
        _open_api_section(page)
        for sel in KEY_TTL_FIELDS.values():
            assert page.get_attribute(sel, "readonly") is not None
            assert not page.is_editable(sel)
        assert page.is_disabled("#btn-save")
    finally:
        app.config["CONFIG_EDITOR"] = original


@pytest.mark.parametrize("updates, toast, alert", [
    ({"context_window": 32768}, "Updated: context size. models.dev unreachable", "alert-success"),
    ({}, "models.dev unreachable", "alert-secondary"),
])
def test_editor_update_reports_unreachable_modelsdev(editor, monkeypatch, updates, toast, alert):
    """Update says "models.dev unreachable" when the fetch failed, both alongside
    the changes the endpoint supplied and when there are none."""
    from lumen.services import model_sync
    page, cfg, posted = editor
    cfg.write_text(MODELS_CONFIG)
    monkeypatch.setattr(model_sync, "sync_model", lambda model_def: {
        "updates": updates, "removals": [], "matched": None, "endpoint_ok": True,
        "modelsdev_price": None, "modelsdev_ok": False,
    })

    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-ctx")
    page.click("#btn-sync-model")
    page.wait_for_selector(f"#cfg-toast .{alert}")

    assert page.text_content("#cfg-toast .alert").strip() == toast
    assert page.input_value("#mdl-ctx") == ("32768" if updates else "")
    assert posted[-1]["name"] == "cached-model"


RATE_CONFIG = """\
version: 3
app:
  name: Lumen
  secret_key: real-secret
rate_limiting:
  chat: 120 per minute
  embedding: 500 per minute
  audio: 20 per minute
  storage_url: redis://cache:6379/0
"""


def _open_rate_section(page):
    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-rate_limiting")
    page.wait_for_selector("#rl-chat")


def _save_rate(page, cfg):
    """Save and return the saved rate_limiting section."""
    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=Saved successfully")
    return yaml.safe_load(cfg.read_text())["rate_limiting"]


def test_editor_round_trips_all_rate_limits(editor):
    """Loaded chat/embedding/audio survive a save, from any section."""
    page, cfg, _ = editor
    cfg.write_text(RATE_CONFIG)
    expected = {
        "chat": "120 per minute", "embedding": "500 per minute",
        "audio": "20 per minute", "storage_url": "redis://cache:6379/0",
    }

    # Saving from another section leaves rate_limiting untouched.
    _open_api_section(page)
    assert _save_rate(page, cfg) == expected

    _open_rate_section(page)
    _run_all_checks(page.content().encode(), "/admin/config (Rate Limiting section)")
    assert page.input_value("#rl-chat") == "120 per minute"
    assert page.input_value("#rl-embed") == "500 per minute"
    assert page.input_value("#rl-audio") == "20 per minute"
    assert _save_rate(page, cfg) == expected


def test_editor_omits_blank_embedding_and_audio(editor):
    page, cfg, _ = editor
    cfg.write_text(RATE_CONFIG)
    _open_rate_section(page)

    page.fill("#rl-embed", "")
    page.fill("#rl-audio", "")
    # Blank fields show the effective chat value, and follow it as it changes.
    assert page.get_attribute("#rl-embed", "placeholder") == "120 per minute"
    page.fill("#rl-chat", "60 per minute")
    assert page.get_attribute("#rl-audio", "placeholder") == "60 per minute"
    assert _save_rate(page, cfg) == {"chat": "60 per minute", "storage_url": "redis://cache:6379/0"}

    page.fill("#rl-embed", "300 per minute")
    page.fill("#rl-audio", "10 per minute")
    assert _save_rate(page, cfg) == {
        "chat": "60 per minute", "embedding": "300 per minute",
        "audio": "10 per minute", "storage_url": "redis://cache:6379/0",
    }


@pytest.mark.parametrize("section", ["api", "rate_limiting"])
def test_editor_saves_legacy_limit_as_chat(editor, section):
    page, cfg, posted = editor
    cfg.write_text(_CONFIG + "rate_limiting:\n  limit: 45 per minute\n")
    page.goto(f"{ORIGIN}/admin/config")
    page.click(f"#nav-{section}")
    if section == "rate_limiting":
        page.wait_for_selector("#rl-chat")
        assert page.input_value("#rl-chat") == "45 per minute"
        assert page.get_attribute("#rl-embed", "placeholder") == "45 per minute"

    assert _save_rate(page, cfg) == {"chat": "45 per minute"}
    assert "limit" not in posted[0]["rate_limiting"]


@pytest.mark.parametrize("field, label", [
    ("#rl-chat", "Chat"), ("#rl-embed", "Embedding"), ("#rl-audio", "Audio"),
], ids=["chat", "embedding", "audio"])
def test_editor_refuses_to_save_malformed_rate_limit(editor, field, label):
    """flask-limiter drops a limit it cannot parse, which would leave the route uncapped."""
    page, cfg, posted = editor
    cfg.write_text(RATE_CONFIG)
    _open_rate_section(page)

    page.fill(field, "30 per minuet")
    assert page.get_attribute(field, "aria-invalid") == "true"
    assert "30 per minute" in page.text_content(f"{field}-err")
    page.click("#btn-save")
    page.wait_for_selector(f"#cfg-toast >> text=the {label} limit must be a rate")

    assert posted == []
    assert cfg.read_text() == RATE_CONFIG

    # Every format limits.parse_many accepts passes the guard and saves.
    page.fill(field, "10/second; 500 PER 2 hours")
    assert page.get_attribute(field, "aria-invalid") == "false"
    assert _save_rate(page, cfg)[{"#rl-chat": "chat", "#rl-embed": "embedding", "#rl-audio": "audio"}[field]] == (
        "10/second; 500 PER 2 hours"
    )


@pytest.mark.parametrize("key", ["chat", "limit"])
def test_editor_refuses_a_loaded_malformed_chat_limit_from_any_section(editor, key):
    """A typo already on disk is not saved back from a section without the field."""
    page, cfg, posted = editor
    bad = _CONFIG + f"rate_limiting:\n  {key}: 30 per minuet\n"
    cfg.write_text(bad)
    _open_api_section(page)

    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=the Chat limit must be a rate")
    assert posted == []
    assert cfg.read_text() == bad


def test_server_rejects_malformed_chat_limit_the_editor_lets_through(editor):
    """The server check (validate_config_structure) holds even without the client guard."""
    page, cfg, posted = editor
    cfg.write_text(RATE_CONFIG)
    _open_rate_section(page)

    # Skip saveConfig()'s client-side guard and post straight away.
    page.evaluate("""() => {
        state.data.rate_limiting.chat = '30 per minuet';
        const snapshot = clone(orderedData());
        beginSave(snapshot);
        return doSave(snapshot);
    }""")
    page.wait_for_selector("#cfg-toast >> text=Save failed")
    assert "rate_limiting.chat" in page.text_content("#cfg-toast")
    assert posted[-1]["rate_limiting"]["chat"] == "30 per minuet"
    assert cfg.read_text() == RATE_CONFIG


# "" is left out on purpose: the editor treats an empty field as unset (the key is
# omitted), while is_valid_rate_limit("") is False.
_RATE_LIMIT_PROBES = [
    "30 per minute", "30/minute", "1/second; 5/minute", "30 per 2 minutes", "120 PER Minute",
    "5 per hour|20 per day", "  5 / hour  ", "30perminute", "10/second, 500/hour",
    "30 per minuet", "10 per s", "30 per minute,", "20", "abc", "1 per week", "1.5 per minute", ";",
]


def test_editor_rate_limit_grammar_matches_the_server(editor):
    """The editor's check gives the server's answer (is_valid_rate_limit)."""
    page, _, _ = editor
    _open_rate_section(page)
    got = page.evaluate("probes => probes.map(rateLimitValid)", _RATE_LIMIT_PROBES)
    assert dict(zip(_RATE_LIMIT_PROBES, got)) == {p: is_valid_rate_limit(p) for p in _RATE_LIMIT_PROBES}


_CONFLICT_CONFIG = _CONFIG + "rate_limiting:\n  chat: 120 per minute\n  limit: 2 per minute\n"


@pytest.mark.parametrize("section", ["api", "rate_limiting"])
def test_editor_refuses_to_save_both_chat_and_limit(editor, section):
    """Both keys on disk is an error the server rejects; the editor must not resolve it silently."""
    page, cfg, posted = editor
    cfg.write_text(_CONFLICT_CONFIG)
    page.goto(f"{ORIGIN}/admin/config")
    page.click(f"#nav-{section}")
    if section == "rate_limiting":
        page.wait_for_selector("#rl-conflict")
        assert "2 per minute" in page.text_content("#rl-conflict")

    page.click("#btn-save")
    page.wait_for_selector("#cfg-toast >> text=sets both chat and the deprecated limit")
    assert posted == []
    assert cfg.read_text() == _CONFLICT_CONFIG


def _click_save(page, toast):
    """Save and wait for a toast containing `toast` (cleared first, so a repeat is a new toast)."""
    page.evaluate("document.getElementById('cfg-toast')?.remove()")
    page.click("#btn-save")
    page.wait_for_selector(f"#cfg-toast >> text={toast}")


def _saved_twice(page, cfg, posted, chat):
    """Two saves in a row each write `chat` only: displayed value, payload and YAML."""
    for _ in range(2):
        _click_save(page, "Saved successfully")
        assert page.input_value("#rl-chat") == chat
        assert posted[-1]["rate_limiting"] == {"chat": chat}
        assert yaml.safe_load(cfg.read_text())["rate_limiting"] == {"chat": chat}
    assert page.locator("#rl-conflict").count() == 0


@pytest.mark.parametrize("button, chat", [("#rl-keep-chat", "120 per minute"), ("#rl-keep-limit", "2 per minute")])
def test_editor_resolves_chat_and_limit_conflict(editor, button, chat):
    page, cfg, posted = editor
    cfg.write_text(_CONFLICT_CONFIG)
    _open_rate_section(page)
    _run_all_checks(page.content().encode(), "/admin/config (Rate Limiting conflict)")
    page.click(button)

    assert page.locator("#rl-conflict").count() == 0
    _saved_twice(page, cfg, posted, chat)


def test_editor_blanked_chat_never_resolves_the_conflict(editor):
    """Blanking Chat and saving again and again never drops both caps to the default."""
    page, cfg, posted = editor
    cfg.write_text(_CONFLICT_CONFIG)
    _open_rate_section(page)
    page.fill("#rl-chat", "")

    for _ in range(2):
        _click_save(page, "sets both chat and the deprecated limit")
        assert page.input_value("#rl-chat") == ""
        assert page.locator("#rl-conflict").count() == 1
    page.click("#nav-api")
    page.wait_for_selector("#keys-max-ttl")
    _click_save(page, "sets both chat and the deprecated limit")

    assert posted == []
    assert cfg.read_text() == _CONFLICT_CONFIG


def test_editor_blanked_chat_then_use_limit_saves_the_limit(editor):
    page, cfg, posted = editor
    cfg.write_text(_CONFLICT_CONFIG)
    _open_rate_section(page)
    page.fill("#rl-chat", "")
    page.click("#rl-keep-limit")

    _saved_twice(page, cfg, posted, "2 per minute")


def test_editor_blanked_chat_then_keep_chat_is_refused(editor):
    """Keeping an empty Chat would mean the default, not either configured cap."""
    page, cfg, posted = editor
    cfg.write_text(_CONFLICT_CONFIG)
    _open_rate_section(page)
    page.fill("#rl-chat", "")
    page.evaluate("document.getElementById('cfg-toast')?.remove()")
    page.click("#rl-keep-chat")
    page.wait_for_selector("#cfg-toast >> text=enter a Chat limit first")

    assert page.locator("#rl-conflict").count() == 1
    _click_save(page, "sets both chat and the deprecated limit")
    assert posted == []
    assert cfg.read_text() == _CONFLICT_CONFIG

    page.fill("#rl-chat", "60 per minute")
    page.click("#rl-keep-chat")
    _saved_twice(page, cfg, posted, "60 per minute")


@pytest.mark.parametrize("rate_limiting, button, chat", [
    ("  chat: 120 per minute\n  limit:\n", "#rl-keep-chat", "120 per minute"),
    ("  chat:\n  limit: 2 per minute\n", "#rl-keep-limit", "2 per minute"),
], ids=["bare-limit", "bare-chat"])
def test_editor_treats_a_bare_key_as_a_conflict(editor, rate_limiting, button, chat):
    """The server checks key presence, so a bare `chat:` or `limit:` beside the other conflicts too."""
    page, cfg, posted = editor
    bad = _CONFIG + "rate_limiting:\n" + rate_limiting
    cfg.write_text(bad)
    _open_api_section(page)
    _click_save(page, "sets both chat and the deprecated limit")
    assert posted == []
    assert cfg.read_text() == bad

    page.click("#nav-rate_limiting")
    page.wait_for_selector("#rl-conflict")
    assert "empty" in page.text_content("#rl-conflict")
    # The empty side cannot be chosen.
    if button == "#rl-keep-chat":
        assert page.is_disabled("#rl-keep-limit")
    else:
        page.evaluate("document.getElementById('cfg-toast')?.remove()")
        page.click("#rl-keep-chat")
        page.wait_for_selector("#cfg-toast >> text=enter a Chat limit first")
        assert page.locator("#rl-conflict").count() == 1
        assert posted == []

    page.click(button)
    _saved_twice(page, cfg, posted, chat)


def test_editor_re_enables_legacy_disabled_model(editor):
    """Saving a model with legacy `active: false` in the real editor strips `active`."""
    page, cfg, posted = editor
    cfg.write_text(
        _CONFIG
        + """\
models:
  - name: glm-5.3-flash
    input_cost_per_million: 1
    output_cost_per_million: 1
    active: false
    aliases:
      - glm-5.2
    endpoints:
      - url: https://api.example.com/v1
        api_key: sk-real
"""
    )
    page.goto(f"{ORIGIN}/admin/config")
    page.click("#nav-models")
    page.wait_for_selector("#mdl-disabled")
    if page.is_checked("#mdl-disabled"):
        page.uncheck("#mdl-disabled")
    page.fill("#mdl-in-cost", "2")
    _save(page)

    saved_model = yaml.safe_load(cfg.read_text())["models"][0]
    assert "active" not in saved_model
    assert "disabled" not in saved_model
    assert saved_model["aliases"] == ["glm-5.2"]
    assert saved_model["input_cost_per_million"] == 2
