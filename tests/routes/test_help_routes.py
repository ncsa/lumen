"""Tests for the help blueprint (/help/*)."""
import re
from http import HTTPStatus

import pytest


def test_help_index_loads(client):
    resp = client.get("/help/")
    assert resp.status_code == HTTPStatus.OK
    assert b"html" in resp.data.lower()


def test_help_index_no_trailing_slash(client):
    resp = client.get("/help", follow_redirects=False)
    assert resp.status_code == HTTPStatus.PERMANENT_REDIRECT
    assert resp.headers["Location"].endswith("/help/")
    followed = client.get("/help", follow_redirects=True)
    assert followed.status_code == HTTPStatus.OK


def test_help_served_docs_replace_example_host(client):
    """Served help pages substitute the user-facing host for lumen.example.com."""
    resp = client.get("/help/api")
    assert resp.status_code == HTTPStatus.OK
    body = resp.data.decode()
    assert "https://lumen.example.com" not in body
    assert "http://localhost/v1" in body


def test_help_connect_has_desktop_clients_anchor(client):
    """The Connect guide renders the "Desktop chat clients" heading with the
    fragment id the chat notice links to (chat.html #desktop-chat-clients)."""
    resp = client.get("/help/connect")
    assert resp.status_code == HTTPStatus.OK
    assert b'id="desktop-chat-clients"' in resp.data


def test_help_connect_no_broken_absolute_app_links():
    """Application-screen links use the substitutable lumen.example.com host, not
    bare /profile, /models, /usage, or /connect absolute paths.

    On the GitHub Pages static site, a bare /profile would resolve to
    https://ncsa.github.io/profile (broken); linking to lumen.example.com keeps
    the link substitutable so both the static site and in-app help stay correct.
    """
    from lumen.blueprints.help.routes import DOCS_DIR

    path = DOCS_DIR / "guides" / "connect.md"
    text = path.read_text(encoding="utf-8")
    for href in ("/profile", "/models", "/usage", "/connect"):
        assert f"]({href})" not in text, f"connect.md still links to {href}"
        assert f"](https://lumen.example.com{href})" in text, (
            f"connect.md missing substitutable link to {href}")


def test_help_connect_substitutes_host_for_app_links(client):
    """In-app help rewrites the lumen.example.com app-screen links to this instance."""
    resp = client.get("/help/connect")
    assert resp.status_code == HTTPStatus.OK
    body = resp.data.decode()
    assert "https://lumen.example.com" not in body
    assert "http://localhost/profile" in body
    assert "http://localhost/models" in body
    assert "http://localhost/usage" in body
    assert "http://localhost/connect" in body
    # Code blocks are syntax-highlighted, so match the text without the spans.
    assert "bash -s -- --server http://localhost" in re.sub(r"<[^>]+>", "", body)


def test_help_unknown_slug_returns_404(client):
    resp = client.get("/help/does-not-exist-ever")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_help_img_serves_file(client):
    with client.get("/help/img/chat.png") as resp:
        assert resp.status_code == HTTPStatus.OK
        assert resp.content_type.startswith("image/")



def test_help_all_nav_slugs(client):
    """Every slug in nav.json should render without error."""
    from lumen.blueprints.help.routes import _SLUG_MAP
    for slug in _SLUG_MAP:
        url = "/help/" if slug == "" else f"/help/{slug}"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK, f"slug {slug!r} returned {resp.status_code}"


def test_rewrite_md_links_image():
    from lumen.blueprints.help.routes import DOCS_DIR, _rewrite_md_links

    intro = DOCS_DIR / "introduction.md"
    # Inline an img reference that points into docs/img/
    content = "![alt](img/chat.png)"
    result = _rewrite_md_links(content, intro)
    assert "/help/img/chat.png" in result


def test_rewrite_md_links_md_to_slug():
    from lumen.blueprints.help.routes import DOCS_DIR, _rewrite_md_links

    intro = DOCS_DIR / "introduction.md"
    content = "[Chat](guides/chat.md)"
    result = _rewrite_md_links(content, intro)
    assert "/help/chat" in result


def test_read_markdown_no_frontmatter():
    from lumen.blueprints.help.routes import DOCS_DIR, _read_markdown

    intro = DOCS_DIR / "introduction.md"
    title, content = _read_markdown(intro)
    assert isinstance(title, str)
    assert isinstance(content, str)


def test_read_markdown_with_frontmatter(tmp_path):
    """_read_markdown correctly parses YAML frontmatter and extracts title."""
    from lumen.blueprints.help.routes import _read_markdown

    md = tmp_path / "test.md"
    md.write_text('---\ntitle: "My Page"\n---\n\nBody content here.\n', encoding="utf-8")
    title, content = _read_markdown(md)
    assert title == "My Page"
    assert "Body content here" in content


def test_read_markdown_malformed_frontmatter(tmp_path):
    """A file starting with --- but missing closing --- falls back to raw content."""
    from lumen.blueprints.help.routes import _read_markdown

    md = tmp_path / "test.md"
    md.write_text("---\ntitle: broken\n", encoding="utf-8")
    title, content = _read_markdown(md)
    assert title == ""
    assert "broken" in content


def test_rewrite_md_links_unknown_image(tmp_path):
    """An image link not under _IMG_DIR is left unchanged."""
    from lumen.blueprints.help.routes import _rewrite_md_links

    fake_file = tmp_path / "page.md"
    fake_file.write_text("", encoding="utf-8")
    content = "![alt](../somewhere/image.png)"
    result = _rewrite_md_links(content, fake_file)
    assert result == content


def test_substitute_actual_host_during_request(app):
    """The example host is replaced with the app's own host while serving."""
    from lumen.blueprints.help.routes import _substitute_actual_host

    with app.test_request_context():
        from flask import request

        result = _substitute_actual_host("curl https://lumen.example.com/v1/models")
        assert "https://lumen.example.com" not in result
        assert result == f"curl {request.host_url.rstrip('/')}/v1/models"


def test_docs_use_consistent_example_host():
    """Every docs page uses https://lumen.example.com, never a variant host."""
    from lumen.blueprints.help.routes import DOCS_DIR, _nav_entries

    offenders = []
    for _, section, filename in _nav_entries():
        if not filename:
            continue
        path = DOCS_DIR / section / filename
        if not path.is_file():
            path = DOCS_DIR / filename
        text = path.read_text(encoding="utf-8")
        if "your-lumen-instance" in text:
            offenders.append(str(path))
        for line in text.splitlines():
            if "lumen.example.com" in line and "https://lumen.example.com" not in line:
                offenders.append(f"{path}: {line}")
    assert not offenders, f"inconsistent example host references:\n{chr(10).join(offenders)}"


_PLACEHOLDER_CONNECT = "https://lumen.example.com/connect"


def test_help_connect_rejects_javascript_forwarded_proto(client):
    """A javascript: X-Forwarded-Proto never turns the page's links into script URLs (#894)."""
    resp = client.get("/help/connect", headers={"X-Forwarded-Proto": "javascript:alert(1)//"})

    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert "javascript:" not in body
    assert 'href="javascript:' not in body
    assert _PLACEHOLDER_CONNECT in body


@pytest.mark.parametrize("proto", [
    "javascript:alert(1)//",
    "x><script>alert(1)</script>",
])
def test_help_connect_keeps_placeholder_for_bad_forwarded_proto(client, proto):
    """A scheme other than http(s) is never written into the page, raw or escaped
    (Markdown escapes the angle brackets, but the payload text would still show)."""
    resp = client.get("/help/connect", headers={"X-Forwarded-Proto": proto})

    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert "alert(1)" not in body
    assert _PLACEHOLDER_CONNECT in body


@pytest.mark.parametrize("headers", [
    {"Host": "evil.com/ x: {a: 1}"},
    {"Host": "evil.com#frag"},
    {"Host": 'evil.com"x: 1'},
    {"Host": "user@evil.com"},
    {"Host": "evil.com/path"},
    {"Host": "evil_host.com"},
    {"Host": "evil.com:99999999"},
    {"X-Forwarded-Host": "evil.com/ x: {a: 1}"},
])
def test_help_connect_keeps_placeholder_for_hosts_that_are_not_bare_origins(client, headers):
    """A malformed Host or X-Forwarded-Host leaves the example host instead of broken links."""
    resp = client.get("/help/connect", headers=headers)

    assert resp.status_code == HTTPStatus.OK
    body = resp.get_data(as_text=True)
    assert _PLACEHOLDER_CONNECT in body
    assert "http:///" not in body


def test_help_uses_valid_forwarded_host_and_proto(client):
    """A bare forwarded origin is still substituted into the help pages."""
    headers = {"X-Forwarded-Host": "lumen.uni.edu", "X-Forwarded-Proto": "https"}

    api = client.get("/help/api", headers=headers)
    assert "https://lumen.uni.edu/v1" in api.get_data(as_text=True)

    connect = client.get("/help/connect", headers=headers)
    text = re.sub(r"<[^>]+>", "", connect.get_data(as_text=True))
    assert "bash -s -- --server https://lumen.uni.edu" in text


def test_substitute_actual_host_keeps_placeholder_for_bad_host(app):
    from lumen.blueprints.help.routes import _substitute_actual_host

    content = "see https://lumen.example.com/connect"
    with app.test_request_context(headers={"Host": "evil.com/path"}):
        assert _substitute_actual_host(content) == content


def test_substitute_actual_host_uses_bare_host(app):
    from lumen.blueprints.help.routes import _substitute_actual_host

    with app.test_request_context(headers={"Host": "lumen.uni.edu"}):
        assert _substitute_actual_host("https://lumen.example.com") == "http://lumen.uni.edu"


@pytest.mark.parametrize("url", ["/help/", "/help/connect"])
def test_help_pages_are_not_stored_by_caches(client, url):
    """Help pages can contain the request host, so caches must never replay them (#894)."""
    resp = client.get(url)

    assert resp.status_code == HTTPStatus.OK
    assert resp.headers["Cache-Control"] == "no-store"
    assert "Host" in resp.vary


def test_help_img_keeps_default_cache_headers(client):
    """Images never contain the host, so they keep send_from_directory's caching."""
    with client.get("/help/img/chat.png") as resp:
        assert resp.status_code == HTTPStatus.OK
        assert "no-store" not in resp.headers.get("Cache-Control", "")
        assert "Host" not in resp.vary
