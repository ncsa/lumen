"""The responsive audit's chat input check passes only a fully visible input bar.

Runs the audit's own probe (scripts/responsive_check.py) on the chat page with
the banner, in the normal layout and in scroll mode, against a bar that is cut
off by a box around it and a bar that is not shown at all.
"""
import sys
from pathlib import Path

import pytest

from tests.ui.test_fill_viewport_zoom import announcement, open_page  # noqa: F401 - fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from responsive_check import PROBE_JS, SCROLL_MODE  # noqa: E402

BREAKS = {
    "normal": None,
    # A box around the bar that clips without scrolling: scrollIntoView cannot move it.
    "clipped": ".chat-main { overflow: clip !important; max-height: 100px !important; }",
    "hidden": ".chat-input-bar { display: none !important; }",
}


@pytest.mark.parametrize("width, height, scroll_mode", [(1280, 800, False), (640, 300, True)],
                         ids=["fixed-layout", "scroll-mode"])
@pytest.mark.parametrize("case", list(BREAKS))
def test_chat_input_check_passes_only_a_fully_visible_bar(
        auth_client, announcement, open_page, width, height, scroll_mode, case):  # noqa: F811
    page = open_page(auth_client, "/chat", width, height)
    if BREAKS[case]:
        page.add_style_tag(content=BREAKS[case])
    probe = page.evaluate(PROBE_JS, SCROLL_MODE)
    assert probe["scrollMode"] is scroll_mode
    assert probe["chatInput"] is (case == "normal")
    assert page.evaluate("scrollY") == 0
