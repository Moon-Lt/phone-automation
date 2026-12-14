import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from phone_automation.cli import Session
from phone_automation.errors import PhoneError
from phone_automation.journal import OperationJournal


def test_committed_reservation_survives_process_exit_before_receipt(tmp_path):
    code = """
import os, sys
from phone_automation.journal import OperationJournal
journal = OperationJournal(sys.argv[1], "phone")
assert journal.begin("request", "tap", {"x": 1, "y": 2}, "first") is None
os._exit(12)
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=20, check=False)
    assert child.returncode == 12
    journal = OperationJournal(tmp_path, "phone")
    lost = journal.begin("request", "tap", {"y": 2, "x": 1}, "second")
    assert lost == journal.get("request")
    assert lost["replayed"] and lost["trace_id"] == "first"
    assert lost["status"] == "unverified" and lost["operation_state"] == "in_doubt"
    assert lost["success"] is None and lost["executed"] is None
    assert lost["error"]["code"] == "OPERATION_IN_DOUBT" and not lost["error"]["retryable"]


def test_simultaneous_reservations_have_one_owner(tmp_path):
    gate = Barrier(6)

    def enter(index):
        journal = OperationJournal(tmp_path / "new", "phone")
        gate.wait(timeout=10)
        return journal.begin("id", "tap", {"x": 1, "y": 2}, str(index))

    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(enter, range(6)))
    assert claims.count(None) == 1
    assert {r["trace_id"] for r in claims if r} == {str(claims.index(None))}


@pytest.mark.parametrize(("status", "success", "executed", "code"), [
    ("verified", True, True, None),
    ("verified", True, False, None),
    ("unverified", None, None, "ADB_TIMEOUT"),
    ("observed_change", None, True, None),
    ("failed", False, True, "POSTCONDITION_TIMEOUT"),
    ("failed", False, False, "PAGE_CHANGED"),
])
def test_finished_receipt_is_terminal_even_for_unknown_execution(tmp_path, status, success, executed, code):
    journal = OperationJournal(tmp_path, "phone")
    assert journal.begin("id", "tap", {"x": 1, "y": 2}, "first") is None
    result = {"action": "tap", "trace_id": "first", "status": status, "success": success, "executed": executed,
                  "error": {"code": code} if code else None}
    journal.finish("id", result)
    fresh = OperationJournal(tmp_path, "phone")
    cached = fresh.begin("id", "tap", {"x": 1, "y": 2, "operation_id": "id"}, "second")
    assert cached == fresh.get("id")
    assert cached["operation_state"] == "finished" and cached["replayed"] is True
    assert cached["trace_id"] == "first" and cached["action"] == "tap"
    assert cached["status"] == status and cached["success"] is success and cached["executed"] is executed
    assert (cached["error"] or {}).get("code") == code
    with pytest.raises(PhoneError) as repeated:
        fresh.finish("id", result)
    assert repeated.value.code == "OPERATION_COMMIT_FAILED"
    assert fresh.get("id") == cached


def test_conflicting_inputs_and_wrong_trace_cannot_replace_owner(tmp_path):
    journal = OperationJournal(tmp_path, "phone")
    assert journal.begin("id", "set_text", {"text": "first"}, "owner") is None
    for action, text in [("set_text", "different"), ("input_text", "first")]:
        with pytest.raises(PhoneError) as exc:
            journal.begin("id", action, {"text": text}, "another")
        assert exc.value.code == "OPERATION_CONFLICT"
    with pytest.raises(PhoneError) as exc:
        journal.finish("id", {"action": "set_text", "trace_id": "another", "status": "verified", "success": True, "executed": True})
    assert exc.value.code == "OPERATION_COMMIT_FAILED"
    assert journal.get("id")["operation_state"] == "in_doubt"


def test_scope_and_unknown_lookup(tmp_path):
    artifacts = tmp_path / "device #1 %"
    first = OperationJournal(artifacts, "A")
    second = OperationJournal(artifacts, "B")
    with pytest.raises(PhoneError) as missing:
        first.get("same")
    assert missing.value.code == "OPERATION_NOT_FOUND"
    assert not artifacts.exists()
    assert first.begin("same", "tap", {}, "a") is None
    with pytest.raises(PhoneError) as missing:
        second.get("same")
    assert missing.value.code == "OPERATION_NOT_FOUND"
    assert second.begin("same", "tap", {}, "b") is None
    assert (first.get("same")["trace_id"], second.get("same")["trace_id"]) == ("a", "b")


def test_secrets_never_reach_sqlite_or_replayed_details(tmp_path):
    secret = "ConfidentialExample42"
    journal = OperationJournal(tmp_path, f"serial-{secret}")
    params = {"selector": {"text": secret}, "text": secret, "expect": {"editor": {"text": secret}}}
    assert journal.begin(secret, "set_text", params, "trace") is None
    journal.finish(secret, {"action": "set_text", "trace_id": "trace", "status": "unverified", "success": None,
                                "executed": True, "before": secret, "after": secret, "target": secret,
                                "error": PhoneError("TEXT_NOT_VERIFIED", secret, page=secret).as_dict(),
                                "screenshots": {"before": secret}, "steps": [{"argument": secret}]})
    receipt = journal.get(secret)
    assert receipt.pop("operation_id") == secret
    assert receipt["step_count"] == 1 and receipt["steps"] == []
    assert secret not in repr(receipt)
    assert all(secret.encode() not in path.read_bytes() for path in tmp_path.iterdir())


def test_storage_failure_blocks_dispatch_and_finalization(tmp_path):
    journal = OperationJournal(tmp_path, "phone")
    journal.path.write_bytes(b"not a sqlite database")
    with pytest.raises(PhoneError) as broken:
        journal.begin("id", "tap", {}, "owner")
    assert broken.value.code == "OPERATION_JOURNAL_ERROR"
    with pytest.raises(PhoneError) as broken:
        journal.finish("id", {"action": "tap", "trace_id": "owner", "status": "verified", "success": True, "executed": True})
    assert broken.value.code == "OPERATION_COMMIT_FAILED"


def test_storage_failure_after_dispatch_keeps_reservation(rig):
    journal = rig.phone.runtime.journal

    def fail_final_write(*_):
        # The operation is already on the device when the receipt write fails.
        with closing(sqlite3.connect(journal.path)) as db:
            db.execute("CREATE TRIGGER no_update BEFORE UPDATE ON operations BEGIN SELECT RAISE(ABORT, 'full'); END")

    rig.device.tap.side_effect = fail_final_write
    request = {"x": 1, "y": 2, "expect": {"package": "demo"}, "operation_id": "tap-once"}
    result = rig.phone.tap(**request)
    assert result["executed"] and result["journal_error"]["code"] == "OPERATION_COMMIT_FAILED"
    assert result["operation_state"] == "in_doubt"
    replay = rig.phone.tap(**request)
    assert replay["replayed"] and replay["error"]["code"] == "OPERATION_IN_DOUBT"
    rig.device.tap.assert_called_once()


def test_disconnected_cli_can_recover_the_original_receipt(rig, monkeypatch):
    first = rig.phone.tap(1, 2, expect={"package": "demo"}, operation_id="operation-a")
    assert first["success"] and not first["replayed"]
    monkeypatch.setattr("phone_automation.cli.connect_device", lambda *_a, **_kw: pytest.fail("Unexpected connection"))
    session = Session(artifacts=rig.artifacts)
    response = session.handle(json.dumps({"action": "get_operation", "serial": rig.device.serial,
                                          "params": {"operation_id": "operation-a"}}))
    assert response["ok"] and response["result"] == rig.phone.get_operation("operation-a")
    assert response["result"]["trace_id"] == first["trace_id"]
    assert response["result"]["replayed"] and response["result"]["success"]
    rig.device.tap.assert_called_once()
