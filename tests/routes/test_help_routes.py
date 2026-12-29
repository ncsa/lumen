"""Tests for the help blueprint (/help/*)."""
import re
from http import HTTPStatus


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


# Relative links still ending in .md after rendering would 404 under /help/:
# the link rewriter only turns a .md link into /help/<slug> when that file is in
# nav.json. Absolute (http/https), root-relative and fragment links are fine.
_RELATIVE_MD_HREF_RE = re.compile(r'href="(?!https?://|/|#|mailto:)([^"]*\.md(?:#[^"]*)?)"')


def test_help_nav_slugs_have_no_relative_md_links(client):
    """Every nav.json slug renders via /help/<slug> with no relative .md href."""
    from lumen.blueprints.help.routes import _nav_entries

    broken = {}
    for slug, _, _ in _nav_entries():
        url = "/help/" if slug == "" else f"/help/{slug}"
        resp = client.get(url)
        assert resp.status_code == HTTPStatus.OK, f"slug {slug!r} returned {resp.status_code}"
        hrefs = _RELATIVE_MD_HREF_RE.findall(resp.data.decode())
        if hrefs:
            broken[slug] = hrefs
    assert not broken, f"relative .md links left in rendered help pages: {broken}"


# Pages that mkdocs lists but the in-app help cannot render, so nav.json leaves
# them out on purpose.
_NAV_SYNC_EXEMPT = {
    # Renders only through the mkdocs swagger-ui plugin; under /help/ it would
    # show an empty page.
    "guides/api-spec.md",
}


def _mkdocs_nav_files(nav):
    for entry in nav:
        if isinstance(entry, str):
            yield entry
        elif isinstance(entry, dict):
            for value in entry.values():
                if isinstance(value, str):
                    yield value
                else:
                    yield from _mkdocs_nav_files(value)


def test_help_nav_matches_mkdocs_nav():
    """Every guides/ and admin/ page in mkdocs.yml's nav is also in nav.json."""
    import io

    from mkdocs.utils import yaml as mkdocs_yaml

    from lumen.blueprints.help.routes import DOCS_DIR, _nav_entries

    mkdocs_cfg = mkdocs_yaml.yaml_load(
        io.StringIO((DOCS_DIR.parent / "mkdocs.yml").read_text(encoding="utf-8")))
    mkdocs_pages = {
        f for f in _mkdocs_nav_files(mkdocs_cfg["nav"])
        if f.endswith(".md") and f.split("/", 1)[0] in ("guides", "admin")
    }
    assert mkdocs_pages, "no guides/ or admin/ pages found in mkdocs.yml nav"

    nav_pages = {f"{section}/{filename}" for _, section, filename in _nav_entries() if filename}
    missing = sorted(mkdocs_pages - _NAV_SYNC_EXEMPT - nav_pages)
    assert not missing, f"pages in mkdocs.yml nav but not in docs/nav.json: {missing}"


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
