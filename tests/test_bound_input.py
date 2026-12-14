from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import native, page

from phone_automation.bound_input import (
    COMPONENT,
    PACKAGE,
    BoundInput,
    _prepare,
    bound_editor,
)
from phone_automation.errors import PhoneError
from phone_automation.models import Element

EDITOR = Element("uiautomator2", (0, 0, 40, 15), resource_id="demo:id/query", package="demo", editable=True)
APK = (Path(__file__).resolve().parents[1] / "assets/bound-input.apk").read_bytes()
TICKET = "78493a25-6763-42d7-b4d7-a545873553e3"


def fake_device(*, sdk="32", users="UserInfo{0:Owner:13}", existing=None):
    state = SimpleNamespace(apk=existing, selected="demo/.OldIme", enabled=set(), ops=[])
    device = Mock()
    device.current_user.return_value = "0"
    def shell(*args, operation):
        state.ops.append(operation)
        if operation == "bound_ime_sdk": return sdk
        if operation == "bound_ime_users": return users
        if operation == "read_ime": return state.selected
        if operation == "enabled_imes": return "\n".join(state.enabled)
        if operation == "discover_bound_ime": return COMPONENT
        if operation == "bound_ime_lookup": return "package:" + PACKAGE if state.apk is not None else ""
        if operation == "bound_ime_path": return "package:/data/app/demo/base.apk"
        if operation == "enable_bound_ime": state.enabled.add(COMPONENT)
        elif operation in {"select_bound_ime", "restore_ime"}: state.selected = args[-1]
        elif operation == "disable_bound_ime": state.enabled.discard(COMPONENT)
        elif operation == "remove_bound_ime":
            state.apk = None
            return "Success"
        elif operation == "bound_input_prepare": return f'Broadcast completed: result=-1, data="{TICKET}"'
        elif operation == "bound_input_commit": return 'Broadcast completed: result=-1, data="accepted"'
        else: raise AssertionError(operation)
        return ""
    def run(args, operation, **kw):
        state.ops.append(operation)
        if operation == "install_bound_ime":
            assert "-r" not in args
            state.apk = APK
            return b"Success"
        if operation == "bound_ime_digest": return state.apk
        raise AssertionError(operation)
    device.shell.side_effect = shell
    device.run.side_effect = run
    return device, state


@pytest.mark.parametrize("sdk", ["23", "28", "32"])
def test_temporary_ime_restores_keyboard_enabled_state_and_package(sdk):
    device, state = fake_device(sdk=sdk)
    with bound_editor(device, EDITOR) as bound:
        bound.commit(text="字🧪")
    assert state.selected == "demo/.OldIme" and not state.enabled and state.apk is None
    selects = [c.args for c in device.shell.call_args_list if c.kwargs["operation"] == "select_bound_ime"]
    assert ("--user" in selects[0]) == (int(sdk) >= 29)
    assert state.ops.count("bound_input_commit") == 1


def test_old_multi_user_device_is_rejected_before_any_ime_change():
    device, state = fake_device(sdk="28", users="UserInfo{0:owner:13}\nUserInfo{10:profile:30}")
    with pytest.raises(PhoneError, match="multi-user"), bound_editor(device, EDITOR):
        pytest.fail("Unexpected input")
    assert state.ops == ["bound_ime_sdk", "bound_ime_users"]


def test_existing_package_with_different_bytes_is_never_replaced():
    device, state = fake_device(existing=b"unrelated")
    with pytest.raises(PhoneError) as err, bound_editor(device, EDITOR):
        pytest.fail("Unexpected input")
    assert err.value.code == "IME_PACKAGE_CONFLICT" and state.apk == b"unrelated"
    assert not any(op in state.ops for op in ("install_bound_ime","remove_bound_ime","enable_bound_ime"))


def test_existing_matching_package_and_enabled_state_survive():
    device, state = fake_device(existing=APK)
    state.enabled.add(COMPONENT)
    with bound_editor(device, EDITOR):
        pass
    assert state.apk == APK and state.enabled == {COMPONENT} and state.selected == "demo/.OldIme"
    assert "install_bound_ime" not in state.ops and "remove_bound_ime" not in state.ops


def test_lost_install_receipt_is_reconciled_using_package_digest():
    device, state = fake_device()
    normal = device.run.side_effect
    def lost(args, operation, **kw):
        data = normal(args, operation, **kw)
        if operation == "install_bound_ime":
            raise PhoneError("ADB_TIMEOUT", "Lost install acknowledgement.")
        return data
    device.run.side_effect = lost
    with pytest.raises(PhoneError) as err, bound_editor(device, EDITOR):
        pytest.fail("Unexpected input")
    assert err.value.code == "ADB_TIMEOUT" and state.apk is None
    assert state.ops.count("remove_bound_ime") == 1 and "select_bound_ime" not in state.ops


def test_prepare_can_retry_binding_but_lost_commit_never_replays():
    device = Mock()
    device.shell.side_effect = ['Broadcast completed: result=0, data="not-ready"',
                                f'Broadcast completed: result=-1, data="{TICKET}"',
                                PhoneError("ADB_RECEIPT_LOST", "No commit receipt")]
    bound = _prepare(device, "0", EDITOR)
    with pytest.raises(PhoneError, match="No commit receipt"):
        bound.commit(action="search")
    assert [c.kwargs["operation"] for c in device.shell.call_args_list] == [
        "bound_input_prepare","bound_input_prepare","bound_input_commit"]


def test_stale_ticket_is_a_known_pre_dispatch_refusal():
    device = Mock()
    device.shell.return_value = 'Broadcast completed: result=0, data="stale"'
    with pytest.raises(PhoneError) as err:
        BoundInput(device, "0", TICKET).commit(text="A")
    assert err.value.code == "PAGE_CHANGED" and err.value.details["dispatched"] is False


@pytest.mark.parametrize(("payload", "expected"), [
    ('result=-1, data="3,1,YfCfmYJi"', ("a🙂b", 3, 1)),
    ('result=-1, data="0,0,"', ("", 0, 0)),
    ('result=0, data="unavailable"', None),
    ('result=0, data="stale"', None),
    ('result=-1, data="1,2,YQ=="', None),
    ('result=-1, data="0,0,===="', None),
    ('result=-1, data="0,0,/w=="', None),
])
def test_editor_read_uses_ticket_and_validates_utf16_positions(payload, expected):
    device = Mock()
    device.shell.return_value = "Broadcast completed: " + payload
    binding = BoundInput(device, "10", TICKET)
    assert binding.editor_state() == expected
    device.shell.assert_called_once_with(
        "am", "broadcast", "--user", "10", "--receiver-foreground",
        "-a", PACKAGE + ".READ", "-p", PACKAGE, "--es", "ticket", TICKET,
        operation="bound_input_read")


def test_installed_ime_must_be_visible_to_input_method_manager_before_enabling():
    device, state = fake_device()
    normal = device.shell.side_effect
    discoveries = iter(["", COMPONENT])
    seen = []
    def registering(*args, operation):
        if operation == "discover_bound_ime":
            seen.append(next(discoveries))
            return seen[-1]
        if operation == "enable_bound_ime":
            assert seen == ["", COMPONENT]
        return normal(*args, operation=operation)
    device.shell.side_effect = registering
    with bound_editor(device, EDITOR):
        pass
    assert state.ops.count("enable_bound_ime") == 1


def test_discovery_timeout_restores_clean_install_without_preparing_or_committing(monkeypatch):
    device, state = fake_device()
    normal = device.shell.side_effect
    device.shell.side_effect = lambda *args, operation: "" if operation == "discover_bound_ime" else normal(*args,operation=operation)
    monkeypatch.setattr("phone_automation.bound_input.time.monotonic", Mock(side_effect=[0,5]))
    with pytest.raises(PhoneError) as err, bound_editor(device, EDITOR):
        pytest.fail("Premature dispatch")
    assert err.value.code == "IME_UNAVAILABLE" and state.apk is None
    assert state.selected == "demo/.OldIme" and not state.enabled
    assert not set(state.ops).intersection({"enable_bound_ime","bound_input_prepare","bound_input_commit"})


def test_restore_failure_retains_primary_write_acknowledgement(rig):
    editor = native("a", resource_id="edit", class_name="EditText", editable=True, focused=True)
    rig.state.page = page(editor)
    binding = Mock()
    @contextmanager
    def broken_restore(_editor):
        yield binding
        raise PhoneError("IME_RESTORE_FAILED", "Failed restoring the test input method.")
    rig.device.bound_editor.side_effect = broken_restore
    result = rig.phone.input_text("b", selector={"resource_id":"edit"})
    assert result["status"] == "unverified" and result["executed"] is True
    assert result["steps"][-1]["acknowledged"] is True and result["error"]["code"] == "IME_RESTORE_FAILED"
    binding.commit.assert_called_once_with(text="b")


def test_replacement_by_another_package_is_reported_and_never_removed():
    device, state = fake_device()
    with pytest.raises(PhoneError) as err, bound_editor(device, EDITOR):
        state.apk = b"unrelated replacement"
        raise PhoneError("ADB_RECEIPT_LOST","Earlier commit acknowledgement lost.")
    assert err.value.code == "IME_RESTORE_FAILED" and err.value.details["cause"] == "IME_PACKAGE_CONFLICT"
    assert err.value.details["original_error"]["code"] == "ADB_RECEIPT_LOST" and "remove_bound_ime" not in state.ops
