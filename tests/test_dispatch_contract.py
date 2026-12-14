"""End-to-end safety properties of Python dispatch and the JSON envelope."""
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page, screen
from jsonschema import Draft202012Validator

from phone_automation.actions import Phone
from phone_automation.adb import Device
from phone_automation.cli import Session
from phone_automation.contract import schema
from phone_automation.errors import PhoneError


@pytest.mark.parametrize("action,params", [
    ("tap", {"x": 10, "y": 12}),
    ("swipe", {"start": [1, 2], "end": [11, 12]}),
    ("scroll", {"direction": "up"}),
    ("scroll_to", {"selector": {"text": "Next"}}),
    ("press_key", {"key": "ENTER"}),
    ("open_link", {"uri": "demo://object"}),
    ("launch_app", {"package": "demo"}),
    ("close_app", {"package": "demo"}),
    ("editor_action", {"action": "send"}),
    ("set_checked", {"selector": {"resource_id": "switch"}, "checked": True}),
])
def test_unverifiable_editor_expectation_rejected_before_any_device_read(rig, action, params):
    params = {**params, "expect": {"editor": {"text": "absent"}}}
    request = {"action": action, "params": params}
    assert not Draft202012Validator(schema()).is_valid(request)
    session = Session()
    session.current = rig.phone
    assert session.handle(json.dumps(request))["error"]["code"] == "INVALID_ARGUMENT"
    assert rig.phone.execute_action(action, **params)["error"]["code"] == "INVALID_ARGUMENT"
    rig.ui.read.assert_not_called()
    assert not rig.device.method_calls


def test_set_text_cannot_use_the_old_value_as_success_evidence(rig):
    result = rig.phone.set_text("new", expect={"editor": {"text": "old"}})
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    rig.ui.read.assert_not_called()
    rig.device.set_text.assert_not_called()


def test_handler_preserves_dispatch_record_after_unexpected_driver_error(rig):
    rig.ui.read.side_effect = [page(), RuntimeError("driver"), RuntimeError("driver")]
    session = Session()
    session.current = rig.phone
    request = json.dumps({"action": "tap", "params": {"x": 1, "y": 2, "operation_id": "once"}})
    response = session.handle(request)
    assert response["error"]["code"] == "INTERNAL_ERROR"
    result = response["result"]
    assert not response["ok"] and result["status"] == "unverified" and result["executed"]
    assert result["steps"][0]["acknowledged"] and json.dumps(response)
    replay = session.handle(request)["result"]
    assert replay["replayed"] and replay["trace_id"] == result["trace_id"] and replay["executed"]
    rig.device.tap.assert_called_once()


def test_lost_receipt_survives_restart_and_does_not_repeat(rig):
    rig.device.tap.side_effect = PhoneError("ADB_RECEIPT_LOST", "disconnected", retryable=True)
    result = rig.phone.tap(10, 10, operation_id="x")
    assert result["executed"] is None and result["status"] == "unverified"
    again = Phone(rig.sense).tap(10, 10, operation_id="x")
    assert again["replayed"] and again["executed"] is None and again["success"] is None
    assert again["trace_id"] == result["trace_id"]
    conflict = rig.phone.tap(10, 15, operation_id="x")
    assert conflict["error"]["code"] == "OPERATION_CONFLICT"
    rig.device.tap.assert_called_once()


def test_verified_tap_retains_receipt_when_optional_after_capture_is_lost(rig):
    rig.device.screen.side_effect = [screen(), PhoneError("ADB_TIMEOUT", "capture")]
    result = rig.phone.tap(10, 10, expect={"package": "demo"}, capture=True)
    assert result["status"] == "verified" and result["executed"]
    assert result["capture_error"]["code"] == "ADB_TIMEOUT"
    assert set(result["screenshots"]) == {"before"}
    rig.device.tap.assert_called_once()


@pytest.mark.parametrize("awake", [True, False])
def test_wakeup_does_not_depend_on_hierarchy_and_never_unlocks(rig, awake):
    rig.ui.read.side_effect = PhoneError("UI_UNAVAILABLE", "service is stopped")
    rig.device.health.side_effect = [{"awake": awake, "locked": True}, {"awake": True, "locked": True}]
    result = rig.phone.press_key("WAKEUP")
    assert result["success"] and result["after"]["locked"]
    assert result["executed"] is not awake
    if awake:
        rig.device.key.assert_not_called()
    else:
        rig.device.key.assert_called_once_with("WAKEUP")
    rig.ui.read.assert_not_called()


def test_handle_rejected_after_reset_and_switch_during_lookup(rig):
    rig.device.connection_epoch = 1
    rig.state.page = page(native("Send"))
    handle = rig.phone.find_element(text="Send")
    rig.device.connection_epoch += 1
    assert handle.click()["error"]["code"] == "PAGE_CHANGED"
    handle = rig.phone.find_element(text="Send")
    other = page(replace(native("Send"), package="other"), package="other", activity="other.Main")
    rig.ui.read.side_effect = [page(native("Loading")), other]
    assert handle.click()["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


def test_missing_native_class_tap_avoids_ocr_and_diagnostic_screenshot(rig):
    rig.state.page = page(native("Go"))
    result = rig.phone.tap(selector={"class_name": "EditText"})
    assert result["error"]["code"] == "ELEMENT_NOT_FOUND"
    rig.ui.read.assert_called_once_with()
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()


@pytest.mark.parametrize("action", ["launch_app", "open_link"])
def test_switching_android_user_before_app_dispatch_is_rejected(rig, action):
    rig.state.page.display = replace(rig.state.page.display, user_id=0)
    device = Device(Mock(), "unplugged")
    device.current_user = Mock(return_value="10")
    device.shell = Mock()
    rig.device.launch.side_effect = device.launch
    rig.device.link_intent.side_effect = device.link_intent
    result = (rig.phone.launch_app("demo", ".Main") if action == "launch_app"
              else rig.phone.open_link("demo://target"))
    assert result["error"]["code"] == "USER_CHANGED" and result["executed"] is False
    device.shell.assert_not_called()
    rig.device.shell.assert_not_called()
