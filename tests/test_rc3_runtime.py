"""Dispatch-count, window and evidence invariants for the RC3 paths."""
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page

from phone_automation.actions import Phone
from phone_automation.errors import PhoneError

FIELD = native("draft", class_name="android.widget.EditText", editable=True, focused=True, enabled=True,
               resource_id="demo:id/draft")
TOGGLE = native("Alerts", class_name="android.widget.Switch", resource_id="demo:id/alerts",
                checkable=True, checked=True, enabled=True, clickable=True)


def original():
    base = page(FIELD)
    return replace(base, display=replace(base.display, user_id=0, window_id="aa", activity_id="bb",
                                         focused_window="demo/demo.Main"))


def popup(base):
    root = native(bounds=(2, 20, 78, 125))
    menu = native(resource_id="android:id/suggestionWindowContainer", ancestors=(0,))
    delete = native(resource_id="android:id/deleteButton", ancestors=(0, 1), clickable=True)
    return replace(page(root, menu, delete),
                   display=replace(base.display, focused_window="PopupWindow:dd", window_id="cc"))


def type_once(rig, base, after):
    rig.state.page = base
    rig.device.set_text.side_effect = lambda *_a, **_kw: setattr(rig.state, "page", after)
    return rig.phone.set_text("new", selector={"resource_id": FIELD.resource_id},
                              recover_editor_popup=True, timeout=.15, operation_id="field")


def test_only_suggestion_popup_can_be_dismissed_then_original_text_must_match(rig):
    base = original()
    restored = replace(base, elements=[replace(FIELD, text="new")])

    def dismiss(*args, operation, timeout):
        assert operation == "dismiss_editor_popup" and timeout <= .15
        assert args[0:2] == ("sh", "-c")
        assert args[-2] == "mCurrentFocus=Window{cc u0 PopupWindow:dd}"
        assert args[-1] == "mFocusedApp=ActivityRecord{bb u0 demo/"
        assert "input keyevent 4" in args[2] and args[-2] not in args[2]
        rig.state.page = restored
        return "DISMISSED"

    rig.device.shell.side_effect = dismiss
    response = type_once(rig, base, popup(base))
    assert response["success"] and response["editor_window_restored"]
    assert [s["operation"] for s in response["steps"]] == ["set_text", "dismiss_editor_popup"]
    assert type_once(rig, base, popup(base))["replayed"]
    rig.device.shell.assert_called_once()
    rig.device.set_text.assert_called_once()
    rig.device.key.assert_not_called()


@pytest.mark.parametrize("change", ["no_marker", "other_title", "other_activity", "other_user", "fullscreen",
                                    "unknown_owner", "different_app", "editable", "another_root", "password"])
def test_untrusted_popup_never_receives_back(rig, change):
    base = original()
    other = popup(base)
    if change == "no_marker":
        other.elements[1] = replace(other.elements[1], resource_id="other")
    elif change == "other_title":
        other.display = replace(other.display, focused_window="demo/.Dialog")
    elif change == "other_activity":
        other.display = replace(other.display, activity_id="other")
    elif change == "other_user":
        other.display = replace(other.display, user_id=10)
    elif change == "fullscreen":
        other.elements[0] = replace(other.elements[0], bounds=(0, 0, 100, 200))
    elif change == "unknown_owner":
        base.display = replace(base.display, window_id=None)
    elif change == "different_app":
        other.display = replace(other.display, package="other")
    elif change == "editable":
        other.elements.append(replace(FIELD, ancestors=(0,)))
    elif change == "another_root":
        other.elements.append(native("Other window"))
    else:
        base.elements[0] = replace(FIELD, password=True)
    result = type_once(rig, base, other)
    assert result["executed"] and result["status"] == "unverified"
    rig.device.shell.assert_not_called()
    rig.device.key.assert_not_called()
    rig.device.set_text.assert_called_once()


@pytest.mark.parametrize("reply", ["CHANGED", "DISMISSED", "", PhoneError("ADB_TIMEOUT", "timeout")])
def test_dismissal_never_retries_either_effect(rig, reply):
    base = original()
    rig.device.shell.side_effect = [reply]
    result = type_once(rig, base, popup(base))
    assert result["executed"] and not result["success"]
    assert rig.phone.get_operation("field")["executed"]
    rig.device.set_text.assert_called_once()
    rig.device.shell.assert_called_once()
    rig.device.key.assert_not_called()


def test_suggestion_recovery_is_opt_in(rig):
    base = rig.state.page = original()
    rig.device.set_text.side_effect = lambda *_a, **_kw: setattr(rig.state, "page", popup(base))
    result = rig.phone.set_text("new", selector={"resource_id": FIELD.resource_id}, timeout=.1)
    assert result["status"] == "unverified"
    rig.device.shell.assert_not_called()


@pytest.mark.parametrize("params,reads", [
    ({}, 1), ({"recheck": True}, 2), ({"expect": {"package": "demo"}}, 2), ({"capture": True}, 3),
])
def test_noop_read_count_and_explicit_recheck(rig, params, reads):
    rig.state.page = page(TOGGLE)
    r = rig.phone.set_checked({"resource_id": TOGGLE.resource_id}, True, **params)
    assert r["success"] and not r["executed"] and r["steps"] == []
    assert rig.ui.read.call_count == reads
    rig.device.click_if_checked.assert_not_called()


def test_noop_does_not_trust_cached_state_or_loading_controls(rig):
    rig.ui.last_page = page(TOGGLE)
    rig.state.page = page(TOGGLE, native(class_name="android.widget.ProgressBar"))
    assert rig.phone.set_checked({"resource_id": TOGGLE.resource_id}, True)["success"]
    assert rig.ui.read.call_count == 2
    rig.state.page = page(replace(TOGGLE, checked=False))
    rig.device.click_if_checked.side_effect = lambda *_: setattr(rig.state, "page", page(TOGGLE))
    assert rig.phone.set_checked({"resource_id": TOGGLE.resource_id}, True)["executed"]
    rig.device.click_if_checked.assert_called_once()


def test_conflicting_inflight_operation_cannot_be_confused_with_device_busy(rig):
    peer = Phone(rig.sense)
    peer.runtime.lock.timeout = .05
    result = []

    def dispatch(*_):
        result.append(peer.tap(9, 10, operation_id="x"))

    rig.device.tap.side_effect = dispatch
    first = rig.phone.tap(1, 2, operation_id="x", expect={"package": "demo"})
    assert first["success"] and result[0]["error"]["code"] == "OPERATION_CONFLICT"
    rig.device.tap.assert_called_once()


def test_timeout_preserves_error_and_only_one_failed_capture_attempt(rig):
    rig.device.screen = Mock(side_effect=PhoneError("ADB_TIMEOUT", "capture failed"))
    reply = rig.phone.tap(10, 20, expect={"package": "later"}, timeout=.1, operation_id="one")
    assert reply["executed"] is True and reply["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert reply["capture_error"]["code"] == "ADB_TIMEOUT"
    assert rig.phone.get_operation("one")["error"]["code"] == "POSTCONDITION_TIMEOUT"
    rig.device.screen.assert_called_once()
