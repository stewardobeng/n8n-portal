"""0.1.105: the workspace card's bottom action row is gone; Actions holds everything.

Steward, 2026-11-15: "remove all the buttons at the bottom and add them to the actions popup,
and make the action popup able to contain all".

The card used to render `.wi-actions`, a full-width flex row of SEVEN duplicate buttons under the
header. Measured on the live portal at 1799x881: the row was 778px wide inside a 812px card whose
header had already claimed most of the grid, so labels wrapped and "Remove AI sandbox" ended up
61px tall on three lines. Every one of those seven actions already existed in the Actions popup
except the package switch, so the fix is: drop the row, finish the popup.

These are static guards on the shipped front end, next to the portal's other UI tests. They pin:
  * no `.wi-actions` markup anywhere and no `.wi-actions` CSS left behind;
  * the Actions popup carries all seven actions with their original data-action names;
  * the package switch kept its data-plan attribute;
  * the card render still ends at the Actions trigger, so a future edit cannot quietly grow the row
    back.
"""
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"
APP_JS = STATIC / "app.js"
STYLES = STATIC / "styles.css"

SEVEN_ACTIONS = ("admin-backup", "admin-update-image", "admin-restart", "admin-switch-plan",
                 "runner-toggle", "sandbox-toggle", "unverified-toggle")


def _js():
    return APP_JS.read_text(encoding="utf-8")


def _css():
    return STYLES.read_text(encoding="utf-8")


def _workspace_actions_modal():
    src = _js()
    start = src.index("function workspaceActionsModal(")
    end = src.index("function confirmLock(", start)
    return src[start:end]


def test_the_card_no_longer_renders_the_bottom_action_row():
    assert "wi-actions" not in _js(), (
        "the workspace card must not render a .wi-actions row; those actions belong in the "
        "Actions popup")
    assert "wi-actions" not in _css(), "the .wi-actions rule is dead and must not linger"


def test_the_card_render_ends_at_the_actions_trigger():
    """Every workspace-card render is logo, title, status, Actions; nothing after the trigger.

    There is more than one card render in app.js (the admin account page and the customer view),
    so this walks ALL of them rather than trusting the first match.
    """
    src = _js()
    marker = "return '<article class=\"workspace-item\">"
    slices = []
    pos = 0
    while True:
        start = src.find(marker, pos)
        if start < 0:
            break
        end = src.index("</article>", start)
        slices.append(src[start:end])
        pos = end
    assert slices, "no workspace card render found: did the markup change shape?"
    assert any("workspace-actions" in card for card in slices), (
        "the Actions trigger must stay on the workspace card")
    for card in slices:
        for action in SEVEN_ACTIONS:
            assert action not in card, (
                "%s must not be rendered inside the card body; it belongs in the Actions popup"
                % action)


def test_the_actions_popup_carries_all_seven_actions():
    modal = _workspace_actions_modal()
    for action in SEVEN_ACTIONS:
        assert ('data-action="%s"' % action) in modal or ("data-action=\\\"%s\\\"" % action) in modal, (
            "%s is missing from the Actions popup" % action)


def test_the_package_switch_keeps_its_data_plan_attribute():
    modal = _workspace_actions_modal()
    assert re.search(r'data-action="admin-switch-plan"[^>]*data-plan=', modal), (
        "the package switch in the popup must keep data-plan; its handler reads it")


def test_the_popup_stacks_its_buttons_in_one_column():
    """A modal grid is one column, so no label has to fit a 778px flex row any more."""
    css = _css()
    assert re.search(r"\.action-stack\s*\{[^}]*gap:", css), (
        "the popup's button stack must define its own tighter gap so all nine items fit")
    modal = _workspace_actions_modal()
    assert 'class="grid action-stack"' in modal
