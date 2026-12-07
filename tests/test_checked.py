import json
from dataclasses import replace
from types import MethodType

import pytest

from conftest import native, page
from phone_automation.adb import Device
from phone_automation.cli import Session
from phone_automation.errors import PhoneError
from phone_automation.uiautomator import parse_hierarchy


SELECTOR = {"resource_id": "demo:id/toggle"}
TOGGLE = native("Alerts", resource_id=SELECTOR["resource_id"], class_name="android.widget.Switch",
                clickable=True, enabled=True, checkable=True, checked=False)


def bind_native(rig, checked, *, count=1):
    rig.device.click_if_checked = MethodType(Device.click_if_checked, rig.device)
    def rpc(method, params):
        if method == "count":
            return count
        assert method == "click"
        addr = params[0]
        if addr["childOrSibling"]:
            addr = addr["childOrSiblingSelector"][-1]
        assert addr["checked"] is not checked
        assert "checkable" not in addr  # Android BySelector rejects the duplicate criterion.
        assert addr["clickable"] and addr["enabled"]
        assert addr["resourceId"] == TOGGLE.resource_id and addr["packageName"] == "demo"
        old = rig.state.page
        # The first card is the scope selected by the caller.
        elements = old.elements.copy()
        index = next(i for i, e in enumerate(elements) if e.resource_id == TOGGLE.resource_id)
        elements[index] = replace(elements[index], checked=checked)
        rig.state.page = replace(old, elements=elements)
        return True
    rig.device.rpc_once.side_effect = rpc


@pytest.mark.parametrize("checked", [True, False])
def test_changes_once_then_same_request_is_a_noop(rig, checked):
    rig.state.page = page(replace(TOGGLE, checked=not checked))
    bind_native(rig, checked)
    request = {"action": "set_checked", "params": {"selector": SELECTOR, "checked": checked, "capture": True}}
    session = Session()
    session.current = rig.phone
    changed = session.handle(json.dumps(request))
    again = session.handle(json.dumps(request))
    assert changed["ok"] and changed["result"]["executed"] is True
    assert changed["result"]["evidence"] == "checked_state_observed"
    assert changed["result"]["postcondition"]["checked"]["observed"] is checked
    assert set(changed["result"]["screenshots"]) == {"before", "after"}
    assert again["ok"] and again["result"]["executed"] is False
    assert again["result"]["steps"] == [] and again["result"]["evidence"] == "checked_state_already_satisfied"
    assert [c.args[0] for c in rig.device.rpc_once.call_args_list] == ["count", "click"]


def test_scoped_switch_does_not_click_other_card(rig):
    panel = native(class_name="Panel", resource_id="card")
    label = native("A", class_name="Label", ancestors=(0,))
    rig.state.page = page(panel, label, replace(TOGGLE, ancestors=(0,)), panel,
                          replace(label, text="B", ancestors=(3,)), replace(TOGGLE, ancestors=(3,)))
    bind_native(rig, True)
    query = {**SELECTOR, "within": {"resource_id": "card", "contains_text": "A"}}
    result = rig.phone.set_checked(query, True)
    assert result["success"] and rig.state.page.elements[-1].checked is False
    addr = rig.device.rpc_once.call_args.args[1][0]
    assert addr["resourceId"] == "card" and addr["childOrSibling"] == ["child", "sibling"]
    assert addr["childOrSiblingSelector"][0]["text"] == "A"


@pytest.mark.parametrize(("nodes", "code"), [
    ([TOGGLE, TOGGLE], "AMBIGUOUS_TARGET"),
    ([replace(TOGGLE, checked=None)], "CHECKED_STATE_UNAVAILABLE"),
    ([replace(TOGGLE, checkable=False)], "CHECKED_STATE_UNAVAILABLE"),
    ([replace(TOGGLE, enabled=False)], "NOT_ACTIONABLE"),
    ([replace(TOGGLE, clickable=None)], "NOT_ACTIONABLE"),
    ([replace(TOGGLE, package="other"), native("Home")], "ELEMENT_NOT_FOUND"),
])
def test_unconfirmed_controls_are_never_clicked(rig, nodes, code):
    rig.state.page = page(*nodes)
    result = rig.phone.set_checked(SELECTOR, True)
    assert result["executed"] is False and result["error"]["code"] == code
    rig.device.click_if_checked.assert_not_called()


def test_native_xml_checkability_distinguishes_a_button_from_a_toggle():
    nodes = parse_hierarchy('<hierarchy><node checked="false" checkable="false"/>'
                            '<node checked="false" checkable="true"/><node checkable="true" checked="mixed"/>'
                            '<node checked="false"/></hierarchy>', (100, 200))
    assert [(e.checkable, e.checked) for e in nodes] == [
        (False, False), (True, False), (True, None), (None, False)]


@pytest.mark.parametrize(("count", "code"), [(0, "PAGE_CHANGED"), (2, "AMBIGUOUS_TARGET")])
def test_live_selector_changed_before_dispatch(rig, count, code):
    rig.state.page = page(TOGGLE)
    bind_native(rig, True, count=count)
    result = rig.phone.set_checked(SELECTOR, True)
    assert result["executed"] is False and result["error"]["code"] == code
    assert [c.args[0] for c in rig.device.rpc_once.call_args_list] == ["count"]


def test_lost_click_receipt_does_not_replay(rig):
    rig.state.page = page(TOGGLE)
    bind_native(rig, True)
    rig.device.rpc_once.side_effect = [1, PhoneError("UI_RPC_ERROR", "click receipt lost")]
    result = rig.phone.set_checked(SELECTOR, True)
    assert result["executed"] is None and result["status"] == "unverified"
    assert [c.args[0] for c in rig.device.rpc_once.call_args_list] == ["count", "click"]


def test_caller_expectation_and_checked_state_must_both_hold(rig):
    rig.state.page = page(TOGGLE, native("Ready"))
    # Receipt even though the control failed to toggle.
    result = rig.phone.set_checked(SELECTOR, True, expect={"element": {"text": "Ready"}}, timeout=.1)
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert result["postcondition"]["checked"]["observed"] is False
    rig.device.click_if_checked.assert_called_once()
    # Already in desired state, extra caller expectation still fails.
    result = rig.phone.set_checked(SELECTOR, False, expect={"package": "other"}, timeout=.1)
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT" and result["executed"] is False
    rig.device.click_if_checked.assert_called_once()


def test_same_id_on_new_activity_does_not_confirm_the_toggle(rig):
    rig.state.page = page(TOGGLE)
    rig.device.click_if_checked.side_effect = lambda *_: setattr(
        rig.state, "page", page(replace(TOGGLE, checked=True), activity="demo.Other"))
    result = rig.phone.set_checked(SELECTOR, True, timeout=.1)
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert result["postcondition"]["checked"]["observed"] is None


@pytest.mark.parametrize("params", [
    {"selector": {"hint": "toggle"}, "checked": True}, {"selector": SELECTOR, "checked": "false"},
    {"selector": SELECTOR}, {"selector": SELECTOR, "checked": True, "expect": {"editor": {"text": "X"}}},
])
def test_invalid_requests_are_rejected_before_observing_device(rig, params):
    session = Session()
    session.current = rig.phone
    reply = session.handle(json.dumps({"action": "set_checked", "params": params}))
    assert reply["error"]["code"] == "INVALID_ARGUMENT"
    rig.ui.read.assert_not_called()
