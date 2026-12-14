"""Faults between keyboard setup, commit and cleanup. No Android device needed."""
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from test_bound_input import APK, EDITOR
from test_ime_session import session_device

from phone_automation.adb import IME, Device
from phone_automation.bound_input import (
    COMPONENT,
    PACKAGE,
    ImeSession,
    expected_ime_user,
)
from phone_automation.errors import PhoneError
from phone_automation.models import Display


def _native_account_device(tmp_path, monkeypatch, *, existing=None):
    """Use Device's account source with a simulated response to the batched shell."""
    device, state = session_device(tmp_path, monkeypatch, existing=existing)
    del device.current_user
    state.account = "0"
    state.paths = ["package:/data/app/demo/base.apk"]
    original = device.shell.side_effect

    def shell(*args, operation):
        if operation == "current_user":
            return state.account
        if operation != "bound_ime_state":
            return original(*args, operation=operation)
        script = args[2]
        assert "settings --user 0 get secure default_input_method" in script
        assert "ime list --user 0 -s" in script
        lines = [state.selected, "--enabled--", *state.enabled, "--packages--"]
        if "stat -c" in script:
            assert "/data/app/demo/base.apk" in script and "pm list" not in script
            lines.append(state.stamp.decode("ascii"))
        elif "pm path --user 0" in script:
            assert f"pm path --user 0 {PACKAGE}" in script and "pm list" not in script
            if state.apk is not None:
                lines.extend(state.paths)
        else:
            assert "pm list packages --user 0" in script
            if state.apk is not None:
                lines.append("package:" + PACKAGE)
        if "am get-current-user" in script and state.account is not None:
            assert script.endswith("am get-current-user && echo --end--")
            lines.extend(("--account--", state.account))
        return "\n".join([*lines, "--end--"])

    device.shell.side_effect = shell
    return device, state


def test_warm_ime_batches_account_checks_but_keeps_live_digest_and_single_commit(tmp_path, monkeypatch):
    device, state = _native_account_device(tmp_path, monkeypatch)
    with expected_ime_user(0), device.bound_editor(EDITOR):
        pass
    device.shell.reset_mock()
    device.run.reset_mock()
    with expected_ime_user(0), device.bound_editor(EDITOR) as binding:
        binding.commit(text="字")
    calls = device.shell.call_args_list
    guards = [c.args[2] for c in calls if c.kwargs["operation"] == "bound_ime_state"]
    assert sum("am get-current-user" in s for s in guards) == 5
    assert sum("stat -c" in s for s in guards) == 3
    assert "pm path --user 0" in guards[0]
    assert not any(c.kwargs["operation"] in {"current_user", "bound_ime_path"} for c in calls)
    assert device.run.call_count == 1 and device.run.call_args.args[1] == "bound_ime_digest"
    assert len(calls) + device.run.call_count == 15
    assert state.ops.count("bound_input_commit") == 1
    assert state.selected == "demo/.OldIme" and not state.enabled
    device.ime_session.close()


@pytest.mark.parametrize(("change", "code"), [
    ("account", "USER_CHANGED"), ("truncated", "USER_UNAVAILABLE"),
    ("stamp", "IME_PACKAGE_CONFLICT"), ("epoch", "PAGE_CHANGED"), ("disabled", "PAGE_CHANGED"),
])
def test_batched_commit_requires_complete_fresh_proof(tmp_path, monkeypatch, change, code):
    device, state = _native_account_device(tmp_path, monkeypatch, existing=APK)
    with pytest.raises(PhoneError) as error, expected_ime_user(0), device.bound_editor(EDITOR) as binding:
        if change == "account":
            state.account = "10"
        elif change == "truncated":
            state.account = None
        elif change == "stamp":
            state.stamp = b"1:91:812"
        elif change == "epoch":
            device.reset_transport()
        else:
            state.enabled.clear()
        binding.commit(action="send")
    assert error.value.code == code and error.value.details["dispatched"] is False
    assert "bound_input_commit" not in state.ops and "remove_bound_ime" not in state.ops


def test_intent_precedes_package_manager_and_survives_interruption(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    normal = device.run.side_effect

    def interrupt(args, operation, **kwargs):
        if operation == "install_bound_ime":
            marker, = tmp_path.glob("*.owner")
            assert marker.read_bytes().startswith(b"pending:")
            normal(args, operation, **kwargs)
            raise KeyboardInterrupt
        return normal(args, operation, **kwargs)

    device.run.side_effect = interrupt
    with pytest.raises(KeyboardInterrupt), device.bound_editor(EDITOR):
        pytest.fail("Installation was interrupted")
    device.ime_session = ImeSession(device)
    device.run.side_effect = normal
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR):
        pytest.fail("Must not adopt an unconfirmed installation")
    assert error.value.code == "IME_PACKAGE_CONFLICT"
    assert error.value.details["installation"] == "unconfirmed"
    assert not {"remove_bound_ime", "bound_input_prepare"}.intersection(state.ops)
    # Once removed independently, a fresh confirmed installation is allowed.
    state.apk = None
    with device.bound_editor(EDITOR):
        pass
    device.ime_session.close()
    assert state.apk is None and not list(tmp_path.glob("*.owner"))


@pytest.mark.parametrize("operation", ["enable_bound_ime", "select_bound_ime"])
def test_successful_shell_without_actual_activation_is_not_prepared(tmp_path, monkeypatch, operation):
    device, state = session_device(tmp_path, monkeypatch, existing=APK)
    normal = device.shell.side_effect
    ignored = operation

    def shell(*args, operation):
        return "" if operation == ignored else normal(*args, operation=operation)

    device.shell.side_effect = shell
    with pytest.raises(PhoneError) as failure, device.bound_editor(EDITOR):
        pytest.fail("Requested IME never became active")
    assert failure.value.details["dispatched"] is False
    assert not {"bound_input_prepare", "bound_input_commit"}.intersection(state.ops)
    assert state.selected == "demo/.OldIme" and not state.enabled


@pytest.mark.parametrize("boundary", ["enable_bound_ime", "bound_input_prepare"])
def test_user_choice_after_enable_or_ticket_survives_without_commit(tmp_path, monkeypatch, boundary):
    device, state = session_device(tmp_path, monkeypatch)
    original = device.shell.side_effect

    def change(*args, operation):
        result = original(*args, operation=operation)
        if operation == boundary:
            state.selected = "other/.Chosen"
        return result

    device.shell.side_effect = change
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR) as binding:
        binding.commit(action="send")
    assert error.value.details["dispatched"] is False
    assert state.selected == "other/.Chosen"
    assert "bound_input_commit" not in state.ops and "restore_ime" not in state.ops
    if boundary == "enable_bound_ime":
        assert "select_bound_ime" not in state.ops


@pytest.mark.parametrize("received", [True, False])
def test_cleanup_keeps_confirmed_or_indeterminate_receipt(tmp_path, monkeypatch, received):
    device, state = session_device(tmp_path, monkeypatch, existing=APK)
    original = device.shell.side_effect

    def faulty(*args, operation):
        if operation == "disable_bound_ime":
            return ""
        result = original(*args, operation=operation)
        if operation == "bound_input_commit" and not received:
            raise PhoneError("ADB_RECEIPT_LOST", "lost")
        return result

    device.shell.side_effect = faulty
    with pytest.raises(PhoneError) as error, device.bound_editor(EDITOR) as binding:
        binding.commit(text="x")
    assert error.value.code == "IME_RESTORE_FAILED"
    assert error.value.details.get("acknowledged") is (True if received else None)
    assert "dispatched" not in error.value.details
    assert state.ops.count("bound_input_commit") == 1 and COMPONENT in state.enabled


def test_false_uninstall_success_preserves_marker(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    with device.bound_editor(EDITOR):
        pass
    original = device.shell.side_effect
    device.shell.side_effect = lambda *args, operation: (
        "Success" if operation == "remove_bound_ime" else original(*args, operation=operation))
    with pytest.raises(PhoneError) as error:
        device.ime_session.close()
    assert error.value.code == "IME_RESTORE_FAILED"
    assert list(tmp_path.glob("*.owner")) and state.apk is not None


@pytest.mark.parametrize("method", ["ascii", "unicode", "editor_action"])
def test_late_guard_is_a_known_refusal_for_all_input_routes(method):
    device = Device(Mock(), "offline")
    display = Display("demo", "demo.Main", (100, 200))
    device.display = Mock(return_value=display)
    device._bound_keyboard = Mock(return_value=nullcontext())
    device._editor_selector = Mock()
    device._keyboard_broadcast = Mock()
    device.shell = Mock()
    reject = Mock(side_effect=PhoneError("PAGE_CHANGED", "Focus moved"))
    with pytest.raises(PhoneError) as error:
        if method == "editor_action":
            device.editor_action("send", EDITOR, display, confirm_editor=reject)
        else:
            device.input_text("字" if method == "unicode" else "x",
                              expected_display=display, confirm_editor=reject)
    reject.assert_called_once()
    assert error.value.details["dispatched"] is False
    device._keyboard_broadcast.assert_not_called()
    device.shell.assert_not_called()


def test_unscoped_success_receipt_survives_ignored_disable():
    device = Device(Mock(), "offline")
    display = Display("demo", "demo.Main", (100, 200), user_id=0)
    device.display = Mock(return_value=display)
    device.current_user = Mock(return_value="0")
    selected = "demo/.Previous"
    enabled = set()

    def shell(*args, operation):
        nonlocal selected
        if operation == "enable_ime":
            enabled.add(IME)
        elif operation in {"select_ime", "restore_ime"}:
            selected = args[-1]
        return {"bound_ime_sdk": "32", "list_imes": IME, "read_ime": selected,
                "enabled_imes": "\n".join(enabled), "ime_ready": f"mCurId={IME} mBoundToMethod=true",
                "commit_text": "Broadcast completed: result=-1"}.get(operation, "")

    device.shell = Mock(side_effect=shell)
    with pytest.raises(PhoneError) as failure:
        device.input_text("字", expected_display=display)
    assert failure.value.code == "IME_RESTORE_FAILED"
    assert failure.value.details["acknowledged"] is True
    assert selected == "demo/.Previous"
