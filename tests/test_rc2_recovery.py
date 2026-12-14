"""Regression cases found by the RC2 review. All devices and effects are simulated."""

import json
from unittest.mock import MagicMock, Mock

import pytest
from conftest import native, page, screen
from test_bound_input import APK, EDITOR
from test_ime_session import session_device

from phone_automation import cli
from phone_automation.actions import Phone
from phone_automation.adb import Adb, Device
from phone_automation.bound_input import COMPONENT, ImeSession
from phone_automation.errors import PhoneError
from phone_automation.perception import Perception


@pytest.mark.parametrize("mode", ["shell", "rpc"])
def test_adb_handshakes_respect_transport_timeout(mode, monkeypatch):
    """Probe actual socket configuration before a stalled handshake, with no I/O."""
    from adbutils import AdbClient, AdbTimeout

    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("PHONE_AUTOMATION_SHELL_TRANSPORT", raising=False)
    wire = MagicMock()
    wire.__enter__.return_value = wire
    wire.check_okay.side_effect = AdbTimeout("simulated stall")
    monkeypatch.setattr("adbutils._adb.AdbConnection", Mock(return_value=wire))
    monkeypatch.setattr(AdbClient, "server_version", Mock(return_value=41))
    device = Device(Mock(timeout=10), "offline")
    device.check_online = Mock()
    with pytest.raises(PhoneError):
        if mode == "shell":
            device.shell("getprop", "ro.build.version.sdk")
        else:
            device.rpc_once("count", [{}])
    actual = wire.conn.settimeout.call_args.args[0]
    assert actual <= device.adb.timeout, (wire.send_command.call_args, actual)


def test_custom_adb_server_must_match_the_ui_transport(monkeypatch):
    """Inspection only. No socket is opened."""
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:192.0.2.5:5038")
    monkeypatch.delenv("ANDROID_ADB_SERVER_HOST", raising=False)
    monkeypatch.delenv("ANDROID_ADB_SERVER_PORT", raising=False)
    adb = Mock(timeout=10)
    adb.devices.return_value = [{"serial": "emulator-5554", "state": "device"}]
    try:
        device = Adb.select(adb, "emulator-5554")
        client = device.transport._client
    except PhoneError:
        return  # Explicitly rejecting an unsupported server prevents cross-routing.
    assert (client.host, client.port) == ("192.0.2.5", 5038)


def test_inflight_duplicate_cannot_report_no_dispatch(rig):
    """Simulate a worker stuck awaiting the first reply beyond the lock timeout."""
    other = Phone(rig.sense)
    other.runtime.lock.timeout = 0.01  # production timeout is 10s, action timeouts reach 120s
    args = {"x": 8, "y": 12, "operation_id": "one-send", "expect": {"package": "demo"}}
    replies = []

    def after_effect(*_):
        # SQLite has committed the reservation but the original action still owns the lock.
        pending = other.get_operation("one-send")
        assert pending["operation_state"] == "in_doubt"
        replies.append((pending, other.tap(**args)))

    rig.device.tap.side_effect = after_effect
    first = rig.phone.tap(**args)
    assert first["status"] == "verified"
    pending, duplicate = replies[0]
    rig.device.tap.assert_called_once()
    assert other.tap(**args)["trace_id"] == first["trace_id"] == pending["trace_id"]
    assert duplicate["executed"] is None and duplicate.get("operation_state") == "in_doubt", (
        duplicate["error"]["code"],
        duplicate["executed"],
        duplicate.get("operation_state"),
    )


def test_bad_rebind_cannot_redirect_a_retry_to_another_phone(rig, monkeypatch):
    """A rejected connect attempt must not silently change the implicit serial."""
    monkeypatch.setattr("phone_automation.runtime.gettempdir", lambda: str(rig.artifacts))
    serial_a, serial_b = "usb-A", "usb-B"
    phones = {}
    for serial in (serial_a, serial_b):
        device = Mock(serial=serial, connection_epoch=0)
        phones[serial] = Phone(Perception(device, rig.ui, rig.ocr, rig.artifacts))
    adb = Mock(spec=Adb)
    adb.devices.return_value = [{"serial": s, "state": "device"} for s in phones]

    def connect(serial, address, **kwargs):
        # Exercise real serial/address validation without ADB or a network.
        return phones[Adb.select(adb, serial, address).serial]

    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session(artifacts=rig.artifacts, persistent=True)
    try:
        assert session.handle(json.dumps({"action": "connect_device", "serial": serial_a}))["ok"]
        request = json.dumps(
            {
                "action": "tap",
                "params": {"x": 8, "y": 12, "operation_id": "send-1", "expect": {"package": "demo"}},
            }
        )
        assert session.handle(request)["ok"]
        bad = session.handle(
            json.dumps(
                {"action": "connect_device", "serial": serial_b, "params": {"address": "192.0.2.8:37901"}}
            )
        )
        assert bad["error"]["code"] == "INVALID_ARGUMENT"
        again = session.handle(request)
        phones[serial_a].device.tap.assert_called_once()
        assert phones[serial_b].device.tap.call_count == 0, (session.serial, again["result"])
        assert not again["ok"] or again["result"]["replayed"]
    finally:
        session.close()


def test_after_capture_reconnect_cannot_reissue_old_tree(rig):
    rig.device.connection_epoch = 0
    rig.state.page = page(native("Go", clickable=True, enabled=True))
    epochs = []

    def read():
        epochs.append(rig.device.connection_epoch)
        return rig.state.page

    def capture():
        if rig.device.tap.called:  # transport recovery during the optional *after* screenshot
            rig.device.connection_epoch += 1
        return screen()

    rig.device.screen.side_effect = capture
    rig.ui.read.side_effect = read
    result = rig.phone.tap(8, 12, capture=True, response="compact", expect={"package": "demo"})
    assert result["status"] == "verified" and result["executed"]
    if 1 in epochs or not (result.get("after") or {}).get("snapshot"):
        return  # A new read or a response lacking reusable references is safe.
    following = rig.phone.tap(ref="e1", snapshot=result["after"]["snapshot"], expect={"package": "demo"})
    assert rig.device.tap.call_count == 1, (epochs, following["status"])


def test_failure_at_install_identity_check_must_leave_a_recovery_record(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    original = device.run.side_effect
    failed = False

    def transient(args, operation, **kwargs):
        nonlocal failed
        if operation == "bound_ime_digest" and not failed:
            failed = True
            device.reset_transport()
            raise PhoneError("DEVICE_DISCONNECTED", "lost after successful installation", retryable=True)
        return original(args, operation, **kwargs)

    device.run.side_effect = transient
    try:
        with device.bound_editor(EDITOR):
            pass
    except PhoneError as exc:
        assert exc.code in {"DEVICE_DISCONNECTED", "IME_RESTORE_FAILED", "PAGE_CHANGED"}
    device.ime_session.close()
    assert failed and "bound_input_commit" not in state.ops
    if state.apk is None:
        return
    # New process with a healthy transport. An ambiguous installation must at
    # least be reported as unresolved before another editor action is allowed.
    device.ime_session = ImeSession(device)
    try:
        with device.bound_editor(EDITOR) as binding:
            binding.commit(action="done")
    except PhoneError as exc:
        assert exc.code in {"IME_PACKAGE_CONFLICT", "IME_RESTORE_FAILED"}
        assert "bound_input_commit" not in state.ops
        return
    finally:
        device.ime_session.close()
    assert state.apk is None, (state.ops, list(tmp_path.glob("*.owner")))


def test_keyboard_selected_during_install_is_not_overwritten(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch)
    original = device.run.side_effect
    chosen = "other/.NewKeyboard"

    def choose(args, operation, **kwargs):
        result = original(args, operation, **kwargs)
        if operation == "install_bound_ime":
            state.selected = chosen
        return result

    device.run.side_effect = choose
    try:
        with device.bound_editor(EDITOR) as binding:
            binding.commit(action="done")
    except PhoneError:
        pass  # Refusing the action is also safe if the new selection survives.
    finally:
        device.ime_session.close()
    assert state.selected == chosen


def test_borrowed_keyboard_not_silently_left_enabled(tmp_path, monkeypatch):
    device, state = session_device(tmp_path, monkeypatch, existing=APK)
    original = device.shell.side_effect

    def ignored_disable(*args, operation):
        if operation == "disable_bound_ime":
            return ""  # shell completed, but the enabled IME list did not change
        return original(*args, operation=operation)

    device.shell.side_effect = ignored_disable
    try:
        with device.bound_editor(EDITOR) as binding:
            binding.commit(action="done")
        device.ime_session.close()
    except PhoneError as exc:
        assert exc.code == "IME_RESTORE_FAILED"
        return
    assert state.ops.count("bound_input_commit") == 1
    assert COMPONENT not in state.enabled
