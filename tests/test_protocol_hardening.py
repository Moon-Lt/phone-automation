"""A malformed row or device diagnostic cannot dispatch twice or close the JSONL session."""
import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import native, page
from jsonschema import Draft202012Validator

from phone_automation import cli
from phone_automation.contract import schema, validate_request
from phone_automation.diagnostics import compact_error
from phone_automation.errors import PhoneError
from phone_automation.models import Element


@pytest.mark.parametrize("line", [
    r'{"action":"tap","params":{"operation_id":"safe","x":1,"y":2},"params":{"x":1,"y":2}}',
    r'{"action":"tap","params":{"x":1,"\u0078":2,"y":3}}',
    r'{"action":"tap","params":{"x":1,"y":2,"expect":{"package":"other","package":"demo"}}}',
    r'{"action":"tap","params":{"x":1,"y":2,"\uDFFF":true}}',
    r'{"action":"tap","params":{"x":1,"y":2,"operation_id":"\uD800"}}',
    r'{"action":"tap","params":{"selector":{"within":{"text":"\uD800"},"text":"Go"}}}',
    r'{"action":"tap","params":{"x":1,"y":2},"serial":"\uD800"}',
    r'{"action":"tap","params":{"x":1,"y":2},"request_id":"\uD800"}',
    r'{"action":"tap","params":{"x":1,"y":2,"timeout":NaN}}',
    r'{"action":"tap","params":{"x":1,"y":2,"timeout":1e999}}',
])
def test_reject_before_connect_or_dispatch(monkeypatch, line):
    connect = Mock()
    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session(persistent=True)
    for _ in range(2):
        reply = session.handle(line)
        assert not reply["ok"] and reply["error"]["code"] == "INVALID_JSON"
        json.dumps(reply, ensure_ascii=False).encode()
    connect.assert_not_called()


def test_byte_framing_recovers_and_runs_only_valid_tap(monkeypatch, rig):
    action = b'"action":"tap","params":{"operation_id":"one","x":6,"y":8,"expect":{"package":"demo"}}'
    rows = [b'{"request_id":"' + key + b'",' + action + b'}'
            for key in (b"\xff", b"\xed\xa0\x80", rb"\ud800", rb"\ud83e\uddea")]
    data = b'{"request_id":"before","action":"unknown"}\n' + b"\r\n".join(rows)
    source = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
    sink = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", source)
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(sink, encoding="utf-8"))
    monkeypatch.setattr(cli, "connect_device", Mock(return_value=rig.phone))
    assert cli.main(["--serve"]) == 0
    first, *failed, last = map(json.loads, sink.getvalue().decode().splitlines())
    assert first["request_id"] == "before"
    assert [r["error"]["code"] for r in failed] == ["INVALID_JSON"] * 3
    assert last["request_id"] == "🧪" and last["ok"] and not last["result"]["replayed"]
    rig.device.tap.assert_called_once_with(6, 8)


def test_python_action_rejects_malformed_text_before_observation(rig):
    result = rig.phone.set_text("bad\udfff")
    assert result["error"]["code"] == "INVALID_ARGUMENT" and not result["executed"]
    rig.ui.read.assert_not_called()
    rig.device.set_text.assert_not_called()


def test_unicode_line_separators_round_trip_in_one_record(monkeypatch):
    key = "a\u0085b\u2028c\u2029d"
    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"request_id": key, "action": "unknown"})))
    monkeypatch.setattr(sys, "stdout", sink)
    assert cli.main(["--serve"]) == 0
    line, = sink.getvalue().splitlines()
    assert json.loads(line)["request_id"] == key


@pytest.mark.parametrize("value", ["\udfff", object(), float("nan")])
def test_bad_driver_diagnostic_keeps_dispatch_receipt_and_next_response(monkeypatch, rig, value):
    result = {"trace_id": "sent", "executed": True, "status": "verified", "error": None,
              "operation_id": "one", "after": {"text": value}}
    rig.phone.execute_action = Mock(return_value=result)
    source = io.StringIO('{"action":"tap","params":{"operation_id":"one","x":6,"y":8}}\n'
                         '{"request_id":"next","action":"get_current_app"}\n')
    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdin", source)
    monkeypatch.setattr(sys, "stdout", sink)
    monkeypatch.setattr(cli, "connect_device", Mock(return_value=rig.phone))
    assert cli.main(["--serve"]) == 0
    first, second = map(json.loads, sink.getvalue().encode().splitlines())
    assert first["trace_id"] == "sent" and first["result"]["executed"] is True
    assert first["result"]["operation_id"] == "one"
    if isinstance(value, str):
        assert first["ok"] and first["result"]["after"]["text"] == "\ufffd"
    else:
        assert first["error"]["code"] == "RESPONSE_SERIALIZATION_FAILED"
    assert second["request_id"] == "next" and second["ok"]
    rig.phone.execute_action.assert_called_once()


@pytest.mark.parametrize("argv", [[], ["--serve"]])
def test_cleanup_failure_does_not_add_a_jsonl_row(monkeypatch, rig, caplog, argv):
    sink = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"action":"connect_device"}\n'))
    monkeypatch.setattr(sys, "stdout", sink)
    monkeypatch.setattr(cli, "connect_device", Mock(return_value=rig.phone))
    rig.phone.close = Mock(side_effect=PhoneError("RESTORE_FAILED", "cleanup"))
    assert cli.main(argv) == 1
    assert json.loads(sink.getvalue())["ok"] and "RESTORE_FAILED" in caplog.text


def test_json_schema_integers_become_driver_integers_without_changing_caller_input(rig):
    params = {"start": [1.0, 2.0], "end": [5.0, 8.0], "duration_ms": 200.0,
              "expect": {"package": "demo"}, "operation_id": "swipe"}
    request = {"action": "swipe", "params": params}
    assert Draft202012Validator(schema()).is_valid(request)
    result = rig.phone.execute_action("swipe", **params)
    assert result["status"] == "verified"
    start, end, duration = rig.device.swipe.call_args.args
    assert all(type(n) is int for n in (*start, *end, duration))
    assert type(params["start"][0]) is float
    session = cli.Session(persistent=True)
    session.current = rig.phone
    request["params"].update(start=[1, 2], end=[5, 8], duration_ms=200)
    assert session.handle(json.dumps(request))["result"]["replayed"]
    rig.device.swipe.assert_called_once()
    request["params"]["start"][0] = 1.5
    assert session.handle(json.dumps(request))["error"]["code"] == "INVALID_ARGUMENT"


def test_window_requirement_is_boolean_in_both_contracts():
    validator = Draft202012Validator(schema())
    request = {"action": "observe", "params": {"require_window": True}}
    assert validator.is_valid(request)
    validate_request(request)
    request["params"]["require_window"] = 1
    assert not validator.is_valid(request)
    with pytest.raises(PhoneError):
        validate_request(request)


def test_compact_candidates_keep_identity_and_do_not_mutate_full_error():
    nodes = [native("a" * 500, resource_id=f"row-{i}").public() for i in range(20)]
    error = PhoneError("AMBIGUOUS_TARGET", "refine", candidates=nodes, total=30).as_dict()
    details = compact_error(error)["details"]
    assert len(details["candidates"]) == 5 and details["candidates_total"] == 30
    assert len(details["candidates"][0]["text"]) < 200
    assert details["candidates"][0]["truncated_fields"] == ["text"]
    assert details["candidates"][0]["bounds"] and details["candidates"][0]["resource_id"] == "row-0"
    assert len(error["details"]["candidates"]) == 20 and len(nodes[0]["text"]) == 500


@pytest.mark.parametrize("mode", ["compact", "full", "delta"])
def test_visual_timeout_carries_one_compact_handoff_or_full_diagnostics(rig, mode):
    rig.state.page = page(*[native(f"Item {i}") for i in range(50)])
    rig.ocr.recognize.return_value = [Element("ocr", (1, 2, 3, 4), text=f"Word {i}") for i in range(60)]
    session = cli.Session(persistent=True)
    session.current = rig.phone
    snapshot = rig.phone.observe()
    params = {"response": mode, "snapshot": snapshot["snapshot"], "ref": "e1",
              "expect": {"element": {"hint": "unknown"}}, "timeout": .15}
    reply = session.handle(json.dumps({"action": "tap", "params": params}))
    assert reply["error"]["code"] == "POSTCONDITION_TIMEOUT"
    failure = reply["error"]["details"]["last_observation"]
    assert failure["code"] == "VISION_REQUIRED"
    details = failure["details"]
    vision = details["vision_request"]
    assert vision["frame"] and Path(vision["screenshot"]).exists()
    assert vision["selector"] == {"hint": "unknown"} and details["page"]["fingerprint"]
    assert reply["result"]["executed"] and reply["trace_id"] == reply["result"]["trace_id"]
    if mode == "full":
        assert reply["error"] == reply["result"]["error"]
        assert len(details["page"]["elements"]) == 50 and len(details["ocr"]) == 60
    else:
        assert reply["result"]["error"]["details"] == {}
        assert "elements" not in details["page"] and "ocr" not in details
        assert details["ocr_sample_count"] == 60
        assert json.dumps(reply).count('"vision_request"') == 1
        assert len(json.dumps(reply, ensure_ascii=False).encode()) < 10000
