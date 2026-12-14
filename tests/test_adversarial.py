"""Check the identity boundaries between observation, dispatch and verification."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page, screen

from phone_automation.adb import Device
from phone_automation.errors import PhoneError
from phone_automation.models import Selector


def reference(rig):
    observation = rig.phone.observe()
    return {"snapshot": observation["snapshot"], "ref": observation["elements"][0]["ref"],
            "response": "delta", "timeout": .1}


def test_another_android_user_cannot_supply_receipt_for_first_user(rig):
    before = page(native("Send", clickable=True, enabled=True))
    before.display = replace(before.display, user_id=0)
    after = page(native("Sent"))
    after.display = replace(after.display, user_id=10)
    rig.state.page = before
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", after)
    result = rig.phone.tap(**reference(rig), expect={"element": {"text": "Sent"}}, operation_id="send")
    assert result["executed"] and not result["success"]
    assert rig.phone.get_operation("send")["status"] != "verified"
    rig.device.tap.assert_called_once()


@pytest.mark.parametrize("expect", [
    {"count": {"selector": {"resource_id": "demo:id/send"}, "equals": 0}},
    {"attributes": {"selector": {"text": "Other"}, "values": {"checked": True}}},
    {"activity": ".Main"},
])
def test_foreign_dialog_cannot_prove_underlying_app_result(rig, expect):
    send = native("Send", resource_id="demo:id/send", clickable=True, enabled=True)
    rig.state.page = page(send)
    dialog = replace(native("Other", checked=True), package="other")
    covered = page(send, dialog)
    covered.display = replace(covered.display, focused_window="other/.Dialog")
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", covered)
    result = rig.phone.tap(**reference(rig), expect=expect)
    assert result["executed"] and not result["success"]
    rig.device.tap.assert_called_once()


def test_reconnect_during_input_binding_invalidates_reference_before_commit(rig):
    editor = native("a", resource_id="demo:id/edit", class_name="android.widget.EditText",
                    focused=True, editable=True, enabled=True)
    rig.state.page = page(editor)
    rig.device.connection_epoch = 0
    binding = Mock()
    binding.commit.side_effect = lambda **_: setattr(rig.state, "page", page(replace(editor, text="ab")))

    @contextmanager
    def reconnect(_):
        rig.device.connection_epoch += 1
        yield binding

    rig.device.bound_editor.side_effect = reconnect
    result = rig.phone.input_text("b", **reference(rig))
    assert result["executed"] is False and not result["success"]
    binding.commit.assert_not_called()


@pytest.mark.parametrize("operation", ["set_text", "click_if_checked", "input_text", "editor_action"])
def test_recovered_display_must_not_authorize_pending_dispatch(operation):
    device = Device(Mock(), "serial")
    control = native("x", resource_id="demo:id/control", class_name="android.widget.EditText",
                     focused=True, enabled=True, checked=False)
    previous = page(control)

    def reconnect():
        device.reset_transport()
        return previous.display

    device.display = Mock(side_effect=reconnect)
    device.rpc_once = Mock(side_effect=lambda method, _: 1 if method == "count" else True)
    device.shell = Mock(return_value="Broadcast completed: result=-1")
    device._bound_keyboard = Mock(return_value=nullcontext())
    with pytest.raises(PhoneError) as failure:
        if operation == "click_if_checked":
            device.click_if_checked(control, Selector(resource_id=control.resource_id), previous)
        elif operation == "set_text":
            device.set_text(control, "new", previous.display)
        elif operation == "input_text":
            device.input_text("new", expected_package=control.package)
        else:
            device.editor_action("send", control, previous.display)
    assert failure.value.details.get("dispatched") is False
    assert all(call.args[0] == "count" for call in device.rpc_once.call_args_list)
    device.shell.assert_not_called()


def test_toggle_reference_must_survive_pre_action_screenshot(rig):
    toggle = native("Option A", resource_id="demo:id/toggle", class_name="android.widget.Switch",
                    checkable=True, checked=False, clickable=True, enabled=True)
    rig.state.page = page(toggle)

    def rebound():
        rig.state.page = page(replace(toggle, text="Option B"))
        return screen()

    rig.device.screen.side_effect = rebound
    result = rig.phone.set_checked(checked=True, capture=True, **reference(rig))
    assert not result["success"] and result["executed"] is False
    rig.device.click_if_checked.assert_not_called()


def test_close_app_must_refuse_new_user_before_force_stop(rig):
    rig.state.page = page(native("Public"))
    rig.state.page.display = replace(rig.state.page.display, user_id=0)
    rig.device.current_user.return_value = "10"
    result = rig.phone.close_app("demo", timeout=.1)
    assert not result["success"] and result["executed"] is False
    rig.device.stop.assert_not_called()


def test_scroll_to_coordinate_fallback_rejects_foreign_overlay(rig):
    container = native("List", bounds=(0, 0, 100, 200), scrollable=True)
    overlay = replace(native("Overlay", bounds=(0, 20, 100, 190), clickable=True), package="other")
    rig.state.page = page(container, overlay)
    result = rig.phone.scroll_to(selector={"resource_id": "missing"}, timeout=.1, max_swipes=1)
    assert not result["success"] and result["executed"] is False
    rig.device.swipe.assert_not_called()
