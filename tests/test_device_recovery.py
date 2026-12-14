"""Fault injection with no ADB server, device or UI service."""
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import screen

from phone_automation.adb import Adb, Device, adb_failure
from phone_automation.errors import PhoneError
from phone_automation.models import Selector
from phone_automation.uiautomator import UIAutomator

DISPLAY = b"cur=100x200\nmFocusedApp=ActivityRecord{abc u10 demo/.Main t3}\nmCurrentFocus=Window{1 u10 demo/.Main}"
XML = '<hierarchy><node text="Ready" package="demo" bounds="[0,0][20,20]"/></hierarchy>'


@pytest.fixture
def device(monkeypatch):
    monkeypatch.setenv("PHONE_AUTOMATION_SHELL_TRANSPORT", "cli")
    monkeypatch.setattr("phone_automation.adb.shutil.which", lambda _: "adb")
    adb = Adb()
    adb.run = Mock()
    return Device(adb, "chosen")


def timeout():
    return PhoneError("ADB_TIMEOUT", "timeout", retryable=True)


def test_health_is_one_shell_without_ui_or_unlock(device):
    device.adb.run.return_value = b"10\n  mWakefulness=Dozing\n  showing=true secure=true\n10\n"
    assert device.health() == {"serial": "chosen", "state": "device", "user_id": 10, "awake": False,
                               "locked": True, "secure": True, "connection_epoch": 0}
    device.adb.run.assert_called_once()
    args, operation = device.adb.run.call_args.args
    assert args[:3] == ["-s", "chosen", "shell"] and operation == "device_health"
    assert "keyevent" not in args[-1] and "dismiss-keyguard" not in args[-1]


def test_health_is_conservative_on_missing_data_or_user_switch(device):
    device.adb.run.side_effect = [b"0\nunknown\n0", b"0\nmWakefulness=Awake\nmKeyguardShowing=false\n0",
                                  b"0\nmWakefulness=Awake\n10", b"unknown"]
    state = device.health()
    assert state["awake"] is None and state["locked"] is None and state["secure"] is None
    state = device.health()
    assert state["awake"] is True and state["locked"] is False
    for code in ("USER_CHANGED", "USER_UNAVAILABLE"):
        with pytest.raises(PhoneError) as error:
            device.health()
        assert error.value.code == code
    assert device.adb.run.call_count == 4


def test_display_binds_user_in_same_read_and_supports_activity_fallback(device):
    device.adb.run.side_effect = [DISPLAY, b"cur=100x200", b"topResumedActivity=ActivityRecord{1 u0 demo/.Main}"]
    display = device.display()
    assert display.user_id == 10 and display.activity == "demo.Main"
    assert device.adb.run.call_count == 1
    assert device.display().user_id == 0
    assert device.adb.run.call_count == 3


def test_same_app_in_a_different_profile_does_not_confirm_focus(device):
    device.adb.run.return_value = DISPLAY.replace(b"Window{1 u10", b"Window{1 u0")
    display = device.display()
    assert display.user_id == 10 and not display.shows_package("demo")


@pytest.mark.parametrize("value", ["ascii", "文字"])
@pytest.mark.parametrize("change", [{"user_id": 0}, {"activity": "demo.Second"}])
def test_input_requires_original_display_and_user_for_both_routes(device, value, change):
    device.adb.run.return_value = DISPLAY
    original = device.display()
    device.display = Mock(return_value=replace(original, **change))
    device._bound_keyboard = Mock(return_value=nullcontext())
    device.shell = Mock()
    with pytest.raises(PhoneError) as err:
        device.input_text(value, expected_package="demo", expected_display=original)
    assert err.value.code == "PAGE_CHANGED" and err.value.details["dispatched"] is False
    device.display.assert_called_once()
    device.shell.assert_not_called()


def test_host_protocol_is_negotiated_once_per_transport_not_per_command(device, monkeypatch):
    from adbutils import AdbClient

    version = Mock(side_effect=[41, 40])
    connection = Mock()
    monkeypatch.setattr(AdbClient, "server_version", version)
    monkeypatch.setattr(AdbClient, "make_connection", Mock(return_value=connection))
    for _ in range(3):
        device.transport.open_transport().close()
    version.assert_called_once()
    assert connection.send_command.call_count == 3
    device.reset_transport()
    device.transport.open_transport().close()
    assert version.call_count == 2 and connection.send_command.call_count == 4
    assert all(c.args[0].endswith(":chosen") for c in connection.send_command.call_args_list)


def test_usb_recovers_one_screenshot_on_same_serial_only(device):
    png = screen().png
    device.adb.run.side_effect = [adb_failure("offline"), b"offline", b"", b"device", png]
    assert device.screen().png == png
    calls = device.adb.run.call_args_list
    assert [c.args[0][2] for c in calls] == ["exec-out", "get-state", "wait-for-device", "get-state", "exec-out"]
    assert all(c.args[0][:2] == ["-s", "chosen"] for c in calls)
    assert all(0 < c.kwargs["timeout"] <= 2 for c in calls[1:4])
    assert device.connection_epoch > 0


def test_reconnect_only_when_wireless_address_was_explicit(device):
    addr = "192.0.2.8:37901"
    connected = f"connected to {addr}".encode()
    device.adb.run.side_effect = [connected, f"{addr} device\n".encode(), timeout(),
                                  b"offline", connected, b"device", b"10"]
    selected = device.adb.select(address=addr)
    assert selected.current_user() == "10"
    assert [c.args[0] for c in device.adb.run.call_args_list[3:6]] == [
        ["-s", addr, "get-state"], ["connect", addr], ["-s", addr, "get-state"]]
    device.adb.run.side_effect = [b"failed to authenticate to 192.0.2.8:37901"]
    with pytest.raises(PhoneError) as err:
        device.adb.select(address=addr)
    assert err.value.code == "DEVICE_UNAUTHORIZED"


@pytest.mark.parametrize("state", [b"unauthorized", b"error: device unauthorized.", adb_failure("device unauthorized")])
def test_lost_authorization_stops_recovery(device, state):
    device.adb.run.side_effect = [timeout(), state]
    with pytest.raises(PhoneError) as err:
        device.health()
    assert err.value.code == "DEVICE_UNAUTHORIZED" and not err.value.retryable
    assert device.adb.run.call_count == 2
    assert err.value.details["recovery"]["cause"] == "ADB_TIMEOUT"


@pytest.mark.parametrize("exc", [EOFError(), ConnectionResetError("连接中断")])
def test_write_receipt_loss_invalidates_without_replay(device, monkeypatch, exc):
    monkeypatch.delenv("ADB_SERVER_SOCKET", raising=False)
    monkeypatch.delenv("PHONE_AUTOMATION_SHELL_TRANSPORT")
    transport = device.transport = Mock()
    transport.shell2.side_effect = exc
    with pytest.raises(PhoneError) as err:
        device.tap(3, 4)
    assert err.value.code == "ADB_RECEIPT_LOST"
    transport.shell2.assert_called_once()
    assert device.connection_epoch > 0 and "transport" not in vars(device)
    device.adb.run.assert_not_called()


def test_display_timeout_rebuilds_entire_ui_snapshot_once(device, monkeypatch):
    ui = UIAutomator(device)
    old = ui._client = Mock()
    old.jsonrpc.dumpWindowHierarchy.return_value = XML.replace("Ready", "Stale")
    fresh = Mock()
    fresh.jsonrpc.dumpWindowHierarchy.return_value = XML
    connect = Mock(return_value=fresh)
    monkeypatch.setattr("uiautomator2.connect", connect)
    device.adb.run.side_effect = [timeout(), b"device", DISPLAY]
    assert ui.read().elements[0].text == "Ready"
    assert ui.last_page.display.user_id == 10
    old.jsonrpc.dumpWindowHierarchy.assert_called_once()
    fresh.jsonrpc.dumpWindowHierarchy.assert_called_once()
    connect.assert_called_once_with(device.transport)
    assert device.transport.serial == "chosen"
    device.reset_transport()
    assert ui.last_page is None


def test_nested_failure_has_single_recovery_budget(device, monkeypatch):
    client = Mock()
    client.jsonrpc.dumpWindowHierarchy.return_value = XML
    monkeypatch.setattr("uiautomator2.connect", Mock(return_value=client))
    device.adb.run.side_effect = [timeout(), b"device", timeout()]
    ui = UIAutomator(device)
    with pytest.raises(PhoneError) as err:
        ui.read()
    assert err.value.code == "ADB_TIMEOUT"
    assert err.value.details["recovery"] == {"operation": "hierarchy", "cause": "ADB_TIMEOUT", "attempts": 1}
    assert client.jsonrpc.dumpWindowHierarchy.call_count == 2 and ui.last_page is None
    assert device.adb.run.call_count == 3


def test_ui_reset_clears_capability_cache_and_reconnects_for_reads_only(device, monkeypatch):
    ui = UIAutomator(device)
    old = ui._client = Mock()
    old.jsonrpc.dumpWindowHierarchy.side_effect = TimeoutError()
    ui._missing_methods.add(("objInfoOfAllInstances", 1))
    new = Mock()
    new.jsonrpc.dumpWindowHierarchy.return_value = XML
    new.jsonrpc.objInfoOfAllInstances.return_value = [{"resourceName": "demo:id/ok"}]
    monkeypatch.setattr("uiautomator2.connect", Mock(return_value=new))
    device.adb.run.side_effect = lambda args, op, **kw: b"device" if op == "connection_check" else DISPLAY
    assert ui.read_active().elements[0].text == "Ready"
    assert ui.last_page is None
    old.jsonrpc.dumpWindowHierarchy.assert_called_once()
    new.jsonrpc.dumpWindowHierarchy.assert_called_once()
    assert ui.candidates(Selector(text="Ready")) == [{"resourceName": "demo:id/ok"}]
    assert ui.candidates(Selector(hint="Ready")) is None
    assert ui.candidates(Selector(text="Ready", within={"text": "card"})) is None
    new.jsonrpc.objInfoOfAllInstances.assert_called_once()
    epoch = device.connection_epoch
    ui.reset()
    assert device.connection_epoch > epoch and ui._client is None


def test_ui_unauthorized_is_terminal_even_if_adb_device_list_is_stale(device):
    ui = UIAutomator(device)
    ui._client = Mock()
    ui._client.jsonrpc.dumpWindowHierarchy.side_effect = RuntimeError("device unauthorized")
    with pytest.raises(PhoneError) as err:
        ui.read()
    assert err.value.code == "DEVICE_UNAUTHORIZED"
    assert ui._client is None and ui.last_page is None
    device.adb.run.assert_not_called()
