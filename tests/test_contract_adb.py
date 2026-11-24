import json
import shlex
import subprocess
import sys
from unittest.mock import MagicMock, Mock

import pytest
from jsonschema import Draft202012Validator

from phone_automation import adb, cli
from phone_automation.contract import schema, validate_request
from phone_automation.errors import PhoneError
from phone_automation.models import Display, Element


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setenv("PHONE_AUTOMATION_SHELL_TRANSPORT", "cli")
    monkeypatch.setattr(adb.shutil, "which", lambda _: "adb")
    return adb.Adb()


def test_adb_detection_device_selection_and_states(monkeypatch, engine):
    engine.run = Mock(return_value=b"List of devices attached\nalpha device model:Pixel\nbeta unauthorized\n")
    assert engine.devices()[0]["model"] == "Pixel"
    with pytest.raises(PhoneError) as err:
        engine.select()
    assert err.value.code == "MULTIPLE_DEVICES"
    assert engine.select("alpha").serial == "alpha"
    with pytest.raises(PhoneError) as err:
        engine.select("beta")
    assert err.value.code == "DEVICE_UNAUTHORIZED"
    engine.run.return_value = b"List of devices attached\nalpha offline\n"
    with pytest.raises(PhoneError) as err:
        engine.select("alpha")
    assert err.value.code == "DEVICE_DISCONNECTED"
    engine.run.return_value = b"List of devices attached\n\n"
    with pytest.raises(PhoneError) as err:
        engine.select()
    assert err.value.code == "DEVICE_DISCONNECTED"
    monkeypatch.setattr(adb.shutil, "which", lambda _: None)
    with pytest.raises(PhoneError) as err:
        adb.Adb()
    assert err.value.code == "ADB_NOT_FOUND"


def test_wireless_connection_and_selection_are_scoped(engine):
    address = "192.0.2.8:37901"
    engine.run = Mock(side_effect=[f"connected to {address}".encode(), f"List of devices attached\n{address} device\n".encode(), b""])
    engine.select(address=address).tap(12, 18)
    calls = engine.run.call_args_list
    assert calls[0].args[0] == ["connect", address]
    assert calls[-1].args[0] == ["-s", address, "shell", "input tap 12 18"]
    with pytest.raises(PhoneError):
        engine.select("another", address=address)
    with pytest.raises(PhoneError):
        engine.select(address="-x:99999")
    engine.run = Mock(return_value=b"failed to connect to 192.0.2.8:37901")
    with pytest.raises(PhoneError) as err:
        engine.select(address=address)
    assert err.value.code == "WIRELESS_CONNECT_FAILED"


def test_remote_argument_quoting_timeout_and_rotated_display(monkeypatch, engine):
    device = adb.Device(engine, "phone")
    special = "a b ' & %s $()"
    proc = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(subprocess, "run", proc)
    device.shell("example", special)
    args = proc.call_args.args[0]
    assert args[:4] == ["adb", "-s", "phone", "shell"] and shlex.split(args[-1]) == ["example", special]
    assert proc.call_args.kwargs["timeout"] == 10 and not proc.call_args.kwargs.get("shell", False)
    proc.side_effect = subprocess.TimeoutExpired("adb", 10)
    with pytest.raises(PhoneError) as err:
        device.screen()
    assert err.value.code == "ADB_TIMEOUT"
    device.shell = Mock(return_value="init=1080x2400 420dpi cur=2400x1080 app=2400x958\nmFocusedApp=ActivityRecord{1c u0 dev.example/.Main t3}")
    display = device.display()
    assert display.size == (2400, 1080) and display.activity == "dev.example.Main"


def test_ime_waits_for_binding_and_restores_keyboard_on_failure(engine):
    dev = adb.Device(engine, "phone")
    reads = iter([f"mCurMethodId={adb.IME} mBoundToMethod=false mInputShown=true",
                  f"mCurMethodId={adb.IME} mBoundToMethod=true"])
    calls = []
    def shell(*args, operation):
        calls.append((operation, args))
        if operation == "ime_ready": return next(reads)
        if operation == "commit_text": return "Broadcast completed: result=0"
        return {"read_ime": "demo/.IME", "list_imes": adb.IME}.get(operation, "")
    dev.shell = shell
    with pytest.raises(PhoneError) as err:
        dev.input_text("你好")
    assert err.value.code == "IME_INPUT_FAILED"
    names = [op for op, _ in calls]
    assert names.count("ime_ready") == 2 and names.count("commit_text") == 1
    assert names[-2:] == ["restore_ime", "disable_temporary_ime"]
    assert calls[-2][1][-1] == "demo/.IME"


def test_set_text_checks_live_selector_uniqueness(engine):
    dev = adb.Device(engine, "phone")
    display = Display("demo", "demo.Main", (100, 200))
    editor = Element("uiautomator2", (10, 20, 90, 50), package="demo", resource_id="demo:id/input",
                     class_name="android.widget.EditText", editable=True, focused=True)
    dev.display = Mock(return_value=display)
    dev._text_rpc = Mock(return_value=2)
    with pytest.raises(PhoneError) as err:
        dev.set_text(editor, "新稿", display)
    assert err.value.code == "AMBIGUOUS_TARGET" and err.value.details["dispatched"] is False
    dev._text_rpc.assert_called_once()
    method, (selector,) = dev._text_rpc.call_args.args
    assert method == "count"
    assert selector["packageName"] == "demo" and selector["resourceId"] == editor.resource_id and selector["focused"]


def test_native_rpc_is_not_replayed_after_lost_ack(monkeypatch, engine):
    from uiautomator2 import core
    dev = adb.Device(engine, "phone")
    dev.check_online = Mock()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.getresponse.side_effect = TimeoutError("socket timed out")
    monkeypatch.setattr(core, "AdbHTTPConnection", Mock(return_value=connection))
    with pytest.raises(PhoneError) as err:
        dev._text_rpc("setText", [{"resourceId": "demo:id/input"}, "一行 ★\n第二行 🧪"])
    assert err.value.code == "UI_RPC_ERROR"
    connection.sock.settimeout.assert_called_once_with(engine.timeout)
    connection.request.assert_called_once()
    assert json.loads(connection.request.call_args.args[2])["params"][1] == "一行 ★\n第二行 🧪"


def test_schema_and_cli_driver_agree_about_bad_requests():
    spec = schema()
    Draft202012Validator.check_schema(spec)
    validator = Draft202012Validator(spec)
    for request in ({"action": "tap", "params": {"x": 3}}, {"action": "tap"},
                    {"action": "tap", "params": {"selector": {"text": "X"}, "x": 1, "y": 1}},
                    {"action": "find_element", "params": {"selector": {"not_a_field": 4}}},
                    {"action": "press_key", "params": {"key": "UNKNOWN"}}, {"action": "shell"}):
        assert not validator.is_valid(request)
        with pytest.raises(PhoneError): validate_request(request)
        response = cli.Session().handle(json.dumps({**request, "request_id": "bad"}))
        assert response["request_id"] == "bad" and response["error"]["code"] == "INVALID_ARGUMENT"
    assert validator.is_valid({"action": "tap", "params": {"selector": {"text": "搜索"}, "expect": {"changed": True}}})
    clear = {"action": "set_text", "params": {"text": ""}}
    assert validator.is_valid(clear)
    validate_request(clear)
    assert not validator.is_valid({**clear, "action": "input_text"})


def test_session_never_falls_back_to_previous_device_after_failed_switch(monkeypatch):
    first = Mock(serial="alpha")
    connect = Mock(side_effect=[first, PhoneError("DEVICE_DISCONNECTED", "offline"), PhoneError("DEVICE_DISCONNECTED", "offline")])
    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session()
    assert session.handle('{"action":"connect_device","serial":"alpha"}')["ok"]
    assert not session.handle('{"action":"connect_device","serial":"beta"}')["ok"]
    reply = session.handle('{"action":"press_key","params":{"key":"BACK"}}')
    assert not reply["ok"] and connect.call_args.args == ("beta",)
    first.execute_action.assert_not_called()


def test_jsonl_process_recovers_after_bad_line_without_a_phone():
    lines = ["bad", '{"request_id":"next","action":"unknown"}']
    proc = subprocess.run([sys.executable, "-m", "phone_automation", "--serve"],
                          input="\n".join(lines), encoding="utf-8", capture_output=True, check=True)
    first, second = map(json.loads, proc.stdout.splitlines())
    assert first["error"]["code"] == "INVALID_JSON" and second["request_id"] == "next"
