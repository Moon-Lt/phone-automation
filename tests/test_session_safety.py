"""Offline tests for routing, schema portability and host file integrity."""
import io
import json
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import test_recording
from jsonschema import Draft202012Validator

from phone_automation import PhoneError, cli
from phone_automation.adb import device_key
from phone_automation.contract import compact_schema, schema, validate_request
from phone_automation.journal import OperationJournal

recorder = test_recording.recorder


@pytest.mark.parametrize("stage", ["validation", "unicode", "conflict", "offline", "wrong_device", "enter", "close"])
def test_failed_switch_publishes_no_new_target_and_blocks_implicit_actions(stage, rig, monkeypatch):
    def no_devices():
        return []

    session = cli.Session(artifacts=rig.artifacts, persistent=True)
    session.current = rig.phone
    old = rig.phone.serial
    other = MagicMock(serial="B")
    other.get_device_info.return_value = {"serial": "B"}
    connect = Mock(return_value=other)
    monkeypatch.setattr(cli, "connect_device", connect)
    monkeypatch.setattr(cli, "list_devices", no_devices)
    request = {"action": "connect_device", "serial": "B"}
    error = PhoneError("DEVICE_DISCONNECTED", "simulated disconnect")
    if stage == "validation":
        request["params"] = {"address": False}
    elif stage == "unicode":
        request["serial"] = "B\udfff"
    elif stage == "conflict":
        request["params"] = {"address": "192.0.2.1:5555"}
    elif stage == "offline":
        connect.side_effect = error
    elif stage == "wrong_device":
        other.serial = "C"
    elif stage == "enter":
        other.__enter__.side_effect = error
    else:
        rig.phone.close = Mock(side_effect=[error, None])

    assert not session.handle(json.dumps(request))["ok"]
    assert session.current is rig.phone and session.serial == old
    if stage in {"wrong_device", "enter", "close"}:
        other.close.assert_called_once()
    calls = connect.call_count
    connect.side_effect = other.__enter__.side_effect = None
    other.serial = "B"
    assert session.handle('{"action":"list_devices"}')["ok"]
    for row in ('{"action":"tap","params":{"x":1,"y":2}}', '{"action":"connect_device"}'):
        assert session.handle(row)["error"]["code"] == "DEVICE_REBIND_REQUIRED"
    assert connect.call_count == calls
    rig.device.tap.assert_not_called()
    other.execute_action.assert_not_called()
    assert session.handle('{"action":"connect_device","serial":"B"}')["ok"]
    assert session.handle('{"action":"get_device_info"}')["result"]["serial"] == "B"
    session.close()


def test_offline_lookup_and_connected_lookup_pin_the_correct_server(rig, monkeypatch):
    monkeypatch.delenv("ANDROID_ADB_SERVER_HOST", raising=False)
    monkeypatch.delenv("ANDROID_ADB_SERVER_PORT", raising=False)
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:192.0.2.7:5038")
    key = device_key(rig.device.serial)
    assert key != rig.device.serial
    for identity, trace in [(key, "remote"), (rig.device.serial, "local")]:
        journal = OperationJournal(rig.artifacts, identity)
        assert journal.begin("id", "tap", {}, trace) is None
    request = json.dumps({"action": "get_operation", "serial": rig.device.serial, "params": {"operation_id": "id"}})
    connect = Mock()
    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session(artifacts=rig.artifacts, persistent=True)
    assert session.handle(request)["result"]["trace_id"] == "remote"
    session.current = rig.phone
    rig.device.identity_key = key
    monkeypatch.delenv("ADB_SERVER_SOCKET")
    assert session.handle(request)["result"]["trace_id"] == "remote"
    session.close()
    assert session.handle(request)["result"]["trace_id"] == "local"
    fake_serial = json.dumps({"action": "get_operation", "serial": key, "params": {"operation_id": "id"}})
    assert session.handle(fake_serial)["error"]["code"] == "INVALID_ARGUMENT"
    connect.assert_not_called()


def test_compact_schema_is_an_exact_local_factorization(monkeypatch):
    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdout", sink)
    assert cli.main(["--schema-compact"]) == 0
    line, = sink.getvalue().splitlines()
    spec = json.loads(line)
    assert spec == compact_schema()
    Draft202012Validator.check_schema(spec)
    definitions = spec.pop("$defs")

    def expand(node):
        if isinstance(node, list):
            return [expand(item) for item in node]
        if isinstance(node, dict):
            if "$ref" in node:
                assert len(node) == 1 and node["$ref"].startswith("#/$defs/")
                return expand(definitions[node["$ref"].removeprefix("#/$defs/")])
            return {k: expand(v) for k, v in node.items()}
        return node

    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdout", sink)
    assert cli.main(["--schema"]) == 0
    original = json.loads(sink.getvalue())
    assert original == schema() == expand(spec)
    assert len(line) < len(json.dumps(original, separators=(",", ":"))) / 2


@pytest.mark.parametrize(("action", "params", "option"), [
    ("set_checked", {"checked": True, "selector": {"resource_id": "toggle"}}, "recheck"),
    ("set_text", {"text": ""}, "recover_editor_popup"),
])
def test_options_are_boolean_and_scoped_to_one_action(action, params, option):
    validator = Draft202012Validator(compact_schema())
    for candidate in (True, False, 1, "false", None):
        request = {"action": action, "params": {**params, option: candidate}}
        if isinstance(candidate, bool):
            assert validator.is_valid(request)
            validate_request(request)
        else:
            assert not validator.is_valid(request)
            with pytest.raises(PhoneError):
                validate_request(request)
    assert not validator.is_valid({"action": "input_text", "params": {"text": "X", option: True}})


def test_same_size_corrupt_image_and_metadata_are_rebuilt_atomically(rig):
    frame = rig.phone.get_screen(preview=False)
    paths = [Path(frame["path"]), rig.artifacts / f'frame-{frame["frame"]}.json']
    originals = [path.read_bytes() for path in paths]
    for path, content in zip(paths, originals):
        path.write_bytes(b"!" * len(content))
    assert rig.phone.get_screen(preview=False) == frame
    assert [path.read_bytes() for path in paths] == originals
    assert not list(rig.artifacts.glob("*.tmp"))


def test_recording_pins_adb_and_retries_only_remote_cleanup(recorder, monkeypatch):
    rig, _, spawn, _ = recorder
    rig.device.adb._server = ("192.0.2.7", 5038)
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:192.0.2.9:5037")
    key = rig.phone.start_recording()["recording_id"]
    assert spawn.call_args.kwargs["env"]["ADB_SERVER_SOCKET"] == "tcp:192.0.2.7:5038"
    rig.device.shell.side_effect = [PhoneError("DEVICE_DISCONNECTED", "offline"), ""]
    result = rig.phone.stop_recording(recording_id=key)
    assert result["sha256"] == sha256(b"video").hexdigest()
    assert result["cleanup_error"] == "RECORDING_CLEANUP_FAILED"
    assert rig.phone.close() is None
    assert [call.kwargs["operation"] for call in rig.device.shell.call_args_list].count("recording_cleanup") == 2
    rig.device.run.assert_called_once()


def test_permanent_cleanup_error_exits_nonzero_with_one_response(recorder, monkeypatch, caplog):
    rig, *_ = recorder
    shell = rig.device.shell.side_effect

    def fail_cleanup(*args, operation, **kwargs):
        if operation == "recording_cleanup":
            raise PhoneError("DEVICE_DISCONNECTED", "offline")
        return shell(*args, operation=operation, **kwargs)

    rig.device.shell.side_effect = fail_cleanup
    monkeypatch.setattr(cli, "connect_device", Mock(return_value=rig.phone))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"action":"start_recording"}\n'))
    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdout", sink)
    assert cli.main(["--serve"]) == 1
    assert json.loads(sink.getvalue())["ok"]
    assert "RECORDING_CLEANUP_FAILED" in caplog.text
    rig.device.run.assert_called_once()


def test_phone_retains_failed_dex_cleanup_for_owner_retry(rig):
    rig.phone.__enter__()
    owner = rig.phone._package_queries
    owner.remote = "/data/local/tmp/phone-automation-packages-test.dex"
    rig.device.shell.side_effect = [PhoneError("DEVICE_DISCONNECTED", "offline"), ""]
    with pytest.raises(PhoneError) as err:
        rig.phone.close()
    assert err.value.code == "APP_QUERY_CLEANUP_FAILED"
    assert rig.phone._package_queries is owner and owner.remote
    rig.phone.close()
    assert rig.phone._package_queries is None and owner.remote is None
