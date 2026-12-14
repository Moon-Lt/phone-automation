"""Regression cases found by the RC2 review. All devices and effects are simulated."""

import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_recording

from phone_automation import PhoneError, cli
from phone_automation.app_query import PackageQuerySession

recorder = test_recording.recorder


def test_repeating_stop_must_not_certify_different_same_size_content(recorder):
    fixture, *_ = recorder
    key = fixture.phone.start_recording()["recording_id"]
    receipt = fixture.phone.stop_recording(recording_id=key)
    path = Path(receipt["path"])
    assert path.read_bytes() == b"video"
    path.write_bytes(b"other")
    with pytest.raises(PhoneError, match=".+"):
        fixture.phone.stop_recording(recording_id=key)


def test_broken_frame_metadata_does_not_make_every_future_refresh_unusable(rig):
    initial = rig.phone.get_screen(preview=False)
    metadata = rig.artifacts / ("frame-" + initial["frame"] + ".json")
    metadata.write_bytes(b"")
    try:
        retry = rig.phone.get_screen(preview=False)
    except PhoneError as exc:
        assert exc.code == "ARTIFACT_ERROR"
        return
    # A successfully returned fresh frame for identical, healthy pixels must work.
    result = rig.phone.tap(x=1, y=1, frame=retry["frame"], expect={"package": "demo"})
    assert result["success"], result["error"]


def test_recording_finalize_failure_cannot_look_like_clean_jsonl_exit(recorder, monkeypatch):
    fixture, *_ = recorder
    fixture.device.run.side_effect = PhoneError("DEVICE_DISCONNECTED", "offline", retryable=True)
    sink = io.StringIO()
    monkeypatch.setattr(cli, "connect_device", Mock(return_value=fixture.phone))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"action":"start_recording"}\n'))
    monkeypatch.setattr(sys, "stdout", sink)
    exit_status = cli.main(["--serve"])
    assert json.loads(sink.getvalue())["ok"]
    assert not list(fixture.artifacts.glob("recording-*/capture.mp4"))
    assert exit_status != 0, "Could not collect a video, but the process exited successfully."


def test_failed_dex_cleanup_can_be_retried_by_its_owner(rig):
    session = PackageQuerySession(rig.device)
    session.remote = "/data/local/tmp/phone-automation-packages-test.dex"
    session.ready = True
    rig.device.shell.side_effect = [PhoneError("DEVICE_DISCONNECTED", "offline", retryable=True), ""]
    try:
        session.close()
    except PhoneError:
        pass
    session.close()
    assert rig.device.shell.call_count == 2 and session.remote is None
