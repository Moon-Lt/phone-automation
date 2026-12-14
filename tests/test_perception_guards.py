"""Offline invariants for fast selectors, window changes and occlusion."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import native, page

from phone_automation import perception
from phone_automation.errors import PhoneError
from phone_automation.models import Selector


@pytest.mark.parametrize("query", [
    Selector(class_name="android.widget.EditText"),
    Selector(description="Editor"),
    Selector(resource_id="id/edit", within={"resource_id": "form"}),
])
def test_native_missing_in_bounded_lookup_needs_no_capture(rig, query):
    rig.state.page = page(native("Ready"))
    with pytest.raises(PhoneError) as err:
        rig.sense.find(query, deadline=perception.time.monotonic() + 1)
    assert err.value.code == "ELEMENT_NOT_FOUND"
    rig.ui.read.assert_called_once_with()
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()


def test_adaptive_poll_never_sleeps_after_deadline(rig, monkeypatch):
    rig.sense.poll = 0.20
    sleeps = []
    monkeypatch.setattr(perception, "time", SimpleNamespace(monotonic=lambda: 1, sleep=sleeps.append))
    for attempt in range(4):
        rig.sense.pause(attempt, 2)
    rig.sense.pause(5, 1.01)
    rig.sense.pause(6, 1)
    assert sleeps == pytest.approx([0.05, 0.10, 0.20, 0.20, 0.01])


@pytest.mark.parametrize("focus", ["Keyguard", "NotificationShade", "another/.Dialog", ""])
def test_visible_background_control_is_never_a_target(rig, focus):
    rig.state.page = page(native("Go", enabled=True, clickable=True, resource_id="demo:id/go"))
    rig.state.page.display = replace(rig.state.page.display, focused_window=focus)
    result = rig.phone.tap(selector={"resource_id": "demo:id/go"}, expect={"package": "demo"})
    assert result["error"]["code"] == "PAGE_CHANGED" and result["executed"] is False
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"package": "other", "activity": "other.Main"},
    {"activity": "demo.Other"},
    {"focused_window": "demo/.Dialog"},
    {"size": (200, 100)},
    {"user_id": 10},
])
def test_poll_cannot_retarget_identical_text_on_a_different_display(rig, changes):
    origin = page(native("Waiting"))
    origin.display = replace(origin.display, user_id=0)
    moved = page(native("Go", clickable=True, enabled=True))
    moved.display = replace(origin.display, **changes)
    rig.ui.read.return_value = moved
    rig.ui.read.side_effect = None
    with pytest.raises(PhoneError) as err:
        rig.sense.find(Selector(text="Go"), origin)
    assert err.value.code == "PAGE_CHANGED"
    rig.device.screen.assert_not_called()
    rig.device.tap.assert_not_called()


def test_touch_rejects_overlays_and_allows_nonoverlapping_or_related_controls(rig):
    parent = native("Panel", clickable=True)
    target = native("Go", clickable=True, enabled=True, ancestors=(0,))
    other = native("Other", clickable=True)
    query = Selector(text="Go")
    initial = page(parent, target, replace(other, bounds=(2, 50, 75, 90)))
    match = rig.sense.find(query, initial)
    assert rig.sense.guard(match, query, current_page=initial).element is target
    for overlay, code in [(other, "AMBIGUOUS_TARGET"), (replace(other, package="foreign"), "PAGE_CHANGED")]:
        with pytest.raises(PhoneError) as err:
            rig.sense.guard(match, query, current_page=page(parent, target, overlay))
        assert err.value.code == code


def test_coordinate_touch_needs_one_actionable_branch():
    parent = native("Panel", clickable=True)
    target = native("Go", clickable=True, enabled=True, ancestors=(0,))
    page(parent, target).guard_point((15, 20))
    with pytest.raises(PhoneError) as err:
        page(parent, target, native("Popup", clickable=True)).guard_point((15, 20))
    assert err.value.code == "AMBIGUOUS_TARGET"


def test_foreign_or_password_title_cannot_bind_scope():
    panel = native(resource_id="card")
    title = native("A", ancestors=(0,))
    target = native("Go", ancestors=(0,))
    selector = Selector(text="Go", within={"resource_id": "card", "contains_text": "A"})
    for label in (replace(title, package="other"), replace(title, password=True)):
        assert not page(panel, label, target).native_matches(selector)
    assert page(panel, title, target).native_matches(selector) == [target]


def test_text_live_guard_refreshes_tree_and_rejects_rebound_id(rig):
    target = native("Go", resource_id="demo:id/go", class_name="Button", focused=False, enabled=True)
    snapshot = rig.state.page = page(target)
    query = Selector(text="Go")
    match = rig.sense.find(query, snapshot)
    row = {"visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40}, "packageName": "demo",
               "className": "Button", "enabled": True, "focused": False, "text": "Go", "resourceName": "demo:id/go"}
    rig.ui.candidates.return_value = [row]
    assert rig.sense.guard(match, query).element is target
    rig.ui.read.assert_called_once_with()
    rig.ui.read.reset_mock()
    rig.ui.candidates.return_value = [{**row, "resourceName": "demo:id/rebound"}]
    rig.state.page = page(replace(target, resource_id="demo:id/rebound"))
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(match, query)
    assert err.value.code == "PAGE_CHANGED"
    rig.ui.read.assert_called_once_with()


def test_user_identity_binds_display_while_layout_hash_stays_v2():
    original = page(native("Unchanged"))
    new_user = replace(original, display=replace(original.display, user_id=10))
    assert original.display != new_user.display
    assert original.fingerprint == new_user.fingerprint == "23801a74638563adb55f"
    assert new_user.summary()["user_id"] == 10


def test_live_match_never_reuses_a_page_across_recovery(rig):
    target = native("Go", resource_id="demo:id/go", class_name="Button", focused=False, enabled=True)
    query = Selector(resource_id=target.resource_id)
    rig.ui.last_page = page(target)
    rig.device.connection_epoch = 1

    def recover(_selector):
        rig.device.connection_epoch += 1
        return [{"visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40}, "packageName": "demo",
                     "className": "Button", "enabled": True, "focused": False, "text": "Go"}]

    rig.ui.candidates.side_effect = recover
    with pytest.raises(PhoneError) as err:
        rig.sense.find(query)
    assert err.value.code == "ELEMENT_NOT_FOUND"
    rig.ui.read.assert_called_once_with()


@pytest.mark.parametrize("ime_still_visible", [False, True])
def test_live_candidate_rechecks_stale_keyboard_overlay(rig, ime_still_visible):
    rows = native("Rows", resource_id="demo:id/list", class_name="ScrollView", enabled=True)
    ime = replace(native("suggestion", clickable=True), package="keyboard")
    rig.ui.last_page = page(rows, ime)
    rig.ui.candidates.return_value = [{"packageName": "demo", "className": "ScrollView", "enabled": True,
        "text": "Rows", "visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40}}]
    rig.state.page = page(rows, ime) if ime_still_visible else page(rows)
    if ime_still_visible:
        with pytest.raises(PhoneError, match="covers"):
            rig.phone.find_element(resource_id=rows.resource_id)
    else:
        assert rig.phone.find_element(resource_id=rows.resource_id).element == rows
    rig.ui.read.assert_called_once_with()
    rig.device.tap.assert_not_called()
