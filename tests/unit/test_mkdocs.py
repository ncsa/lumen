"""Tests for the MkDocs + GitHub Pages publishing setup (mkdocs.yml)."""
import io
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_mkdocs_config():
    from mkdocs.utils import yaml as mkdocs_yaml

    return mkdocs_yaml.yaml_load(io.StringIO((REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def built_site(tmp_path_factory):
    """Build the docs site once with `--strict` and share the output across checks.

    This is the same build the GitHub Pages workflow runs (gh-deploy --strict),
    so it catches broken relative links and missing nav files.
    """
    from click.testing import CliRunner
    from mkdocs.__main__ import build_command

    site_dir = tmp_path_factory.mktemp("mkdocs") / "site"
    result = CliRunner().invoke(
        build_command,
        [
            "--strict",
            "--site-dir",
            str(site_dir),
            "--config-file",
            str(REPO_ROOT / "mkdocs.yml"),
        ],
    )
    assert result.exit_code == 0, result.output
    return site_dir


def test_mkdocs_missing_anchors_fail_strict():
    """Missing heading anchors are upgraded to warnings so `--strict` fails."""
    config = _load_mkdocs_config()
    assert config["validation"]["links"]["anchors"] == "warn", (
        "validation.links.anchors must be 'warn' so broken anchor links fail strict builds"
    )


def test_mkdocs_internal_anchors_resolve(built_site):
    """Every same-page `#anchor` link in the markdown resolves to a real heading."""
    config = _load_mkdocs_config()
    docs_dir = REPO_ROOT / config["docs_dir"]

    for src in sorted(docs_dir.rglob("*.md")):
        text = src.read_text(encoding="utf-8")
        links = re.findall(r"\[[^\]]*\]\(#([^()\s]+)\)", text)
        if not links:
            continue

        rel = src.relative_to(docs_dir)
        html = built_site / rel.with_suffix("") / "index.html"
        assert html.is_file(), f"no built page for {rel}"
        ids = set(re.findall(r'id="([^"]+)"', html.read_text(encoding="utf-8")))

        for anchor in links:
            assert anchor in ids, f"{rel}: link '#{anchor}' has no matching heading id"


def test_mkdocs_mermaid_diagrams_render(built_site):
    """Mermaid blocks are emitted as `.mermaid` elements, not code fences."""
    for page in ("architecture", "dbschema"):
        html = (built_site / page / "index.html").read_text(encoding="utf-8")
        assert 'class="mermaid"' in html, f"{page}: expected a .mermaid element"
        assert "language-mermaid" not in html, f"{page}: mermaid rendered as a code fence"


def test_mkdocs_api_spec_page_embeds_swagger_ui(built_site):
    """The API Spec page embeds a Swagger UI viewer of the copied spec, read-only."""
    page_dir = built_site / "guides" / "api-spec"
    html = (page_dir / "index.html").read_text(encoding="utf-8")

    assert "<swagger-ui" not in html, "swagger-ui tag was not processed"
    iframe = re.search(r'<iframe[^>]*class="swagger-ui-iframe"[^>]*>', html)
    assert iframe, "no Swagger UI iframe on the API Spec page"
    src = re.search(r'src="([^"]+)"', iframe.group(0)).group(1)
    viewer = (page_dir / src).read_text(encoding="utf-8")

    spec_url = re.search(r'url = "([^"]+)"', viewer).group(1)
    copied = (page_dir / spec_url).resolve()
    assert copied == (built_site / "swagger.yaml").resolve()
    assert copied.read_bytes() == (REPO_ROOT / "docs" / "swagger.yaml").read_bytes()
    assert re.search(r'"supportedSubmitMethods":\s*\[\]', viewer), "Try it out must be disabled"
