"""Theme colours: the stylesheet and templates follow the active theme's primary colour.

Each theme's ``head_extras.html`` sets ``--theme-primary``; ``app.css`` and the
templates read it through ``--lumen-primary`` and keep the Illinois navy only as
a fallback.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP_CSS = ROOT / "lumen" / "static" / "css" / "app.css"
TEMPLATES_DIR = ROOT / "lumen" / "templates"
TEMPLATES = sorted(TEMPLATES_DIR.glob("**/*.html"))
THEME_HEADS = sorted(ROOT.glob("themes/*/templates/theme/head_extras.html"))

# Illinois navy, its darker hover shade and its translucent focus-ring form.
NAVY = re.compile(r"#13294b\b|#0e1f38\b|rgba\(\s*19\s*,\s*41\s*,\s*75\s*,", re.IGNORECASE)
# The only places the navy may still appear in app.css: the single
# --lumen-primary fallback, and the existing var(--bubble-*, ...) fallbacks.
ALLOWED = [
    re.compile(r"--lumen-primary\s*:\s*var\(\s*--theme-primary\s*,\s*#13294b\s*\)", re.IGNORECASE),
    re.compile(r"var\(\s*--bubble-[\w-]+\s*,[^)]*\)", re.IGNORECASE),
]
# The only place it may appear in a template: the usage chart colour's fallback
# when --theme-primary is not a 6-digit hex (the line chart appends '22' for its
# fill alpha), as its own declaration line in usage.html.
TEMPLATE_ALLOWED = {
    "usage.html": [re.compile(r"^const CHART_COLOR_FALLBACK = '#13294b';$", re.MULTILINE)],
}
THEME_PRIMARY = re.compile(r"--theme-primary\s*:\s*(#[0-9a-fA-F]{6})\b")


def _hardcoded_navy(text, allowed=ALLOWED):
    for pattern in allowed:
        text = pattern.sub("", text)
    return [
        f"line {text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}"
        for m in NAVY.finditer(text)
    ]


def _luminance(hex_colour):
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_app_css_has_no_hardcoded_navy():
    assert _hardcoded_navy(APP_CSS.read_text()) == []


def _template_navy(name, text):
    return _hardcoded_navy(text, TEMPLATE_ALLOWED.get(name, []))


def test_templates_have_no_hardcoded_navy():
    assert TEMPLATES, "no templates found"
    found = {
        name: hits
        for t in TEMPLATES
        if (hits := _template_navy(name := t.relative_to(TEMPLATES_DIR).as_posix(), t.read_text()))
    }
    assert found == {}


@pytest.mark.parametrize("head", THEME_HEADS, ids=lambda p: p.parents[2].name)
def test_theme_defines_primary(head):
    assert THEME_PRIMARY.search(head.read_text()), f"{head} does not set --theme-primary"


@pytest.mark.parametrize("head", THEME_HEADS, ids=lambda p: p.parents[2].name)
def test_white_text_on_theme_primary_meets_wcag_aa(head):
    match = THEME_PRIMARY.search(head.read_text())
    assert match, f"{head} does not set --theme-primary"
    assert _contrast("#ffffff", match.group(1)) >= 4.5


# ── Keyboard focus ring (WCAG 2.4.7) ─────────────────────────────────────────
FOCUS_RULE = re.compile(r":is\(([^)]*)\):focus-visible\s*\{([^}]*)\}")
# Buttons that draw their own focus outline instead of the shared ring.
OWN_OUTLINE = {"copy-btn", "copy-id-avatar", "model-stat", "announcement-dismiss", "btn-remove-group"}
BUTTON_SOURCES = sorted(
    [*TEMPLATES, *ROOT.glob("themes/*/templates/**/*.html"), *(ROOT / "lumen" / "static" / "js").glob("**/*.js")]
)
BUTTON_TAG = re.compile(r"<button\b[^>]*>")
CLASS_ATTR = re.compile(r"""\bclass=(["'])(.*?)\1""", re.DOTALL)
CREATED_BUTTON = re.compile(r"""\b(\w+)\s*=\s*document\.createElement\(\s*(["'])button\2\s*\)""")


def _top_level_rules(css):
    """The text of each rule at brace depth 0, so not inside @supports or @media."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules, depth, start = [], 0, 0
    for i, ch in enumerate(css):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                rules.append(css[start:i + 1].strip())
                start = i + 1
    return rules


def _shared_focus_classes():
    for rule in _top_level_rules(APP_CSS.read_text()):
        if (m := FOCUS_RULE.fullmatch(rule)) and "solid var(--lumen-primary)" in m.group(2):
            return {c.strip().lstrip(".") for c in m.group(1).split(",")}
    return set()


def test_shared_focus_ring_is_unconditional():
    classes = _shared_focus_classes()
    assert {"btn", "btn-close", "nav-link"} <= classes, "no top-level :is(...):focus-visible primary outline rule"
    assert all(re.fullmatch(r"[\w-]+", c) for c in classes), f"every entry must be a single class: {classes}"


def test_translucent_primary_ring_is_gone():
    assert re.search(r"--lumen-primary-ring(?![-\w])", APP_CSS.read_text()) is None


def _classes(value):
    """Split a class attribute; a template expression (${...}) starts a new token."""
    return [c for c in re.split(r"\s+|\$\{", value) if c]


def _button_classes(text):
    """The class list of every <button> tag, and of every button the script creates."""
    found = []
    for tag in BUTTON_TAG.findall(text):
        m = CLASS_ATTR.search(tag)
        found.append(_classes(m.group(2)) if m else [])
    for name in {m.group(1) for m in CREATED_BUTTON.finditer(text)}:
        assigned = re.findall(rf"""\b{name}\.className\s*=\s*(["'`])(.*?)\1""", text)
        found.extend(_classes(value) for _, value in assigned)
    return found


def test_every_button_has_a_focus_ring():
    allowed = _shared_focus_classes() | OWN_OUTLINE
    missing = {
        f"{path.relative_to(ROOT).as_posix()}: {' '.join(classes) or '(no class)'}"
        for path in BUTTON_SOURCES
        for classes in _button_classes(path.read_text())
        if not allowed & set(classes)
    }
    assert missing == set()
