import io
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from phone_automation import cli, recording
from phone_automation.errors import PhoneError


class FakeAdbProcess:
    def __init__(self):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        self.returncode = None
        self.interrupts = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        if self.returncode is None:
            assert self.stdin.getvalue() == b"\x03"
            self.interrupts += 1
            self.returncode = 0
        return self.returncode


@pytest.fixture
def recorder(rig, monkeypatch):
    fake = FakeAdbProcess()
    spawn = Mock(return_value=fake)
    monkeypatch.setattr(recording.subprocess, "Popen", spawn)
    monkeypatch.setattr(recording.shutil, "which", lambda _: "ffprobe")
    rig.device.adb.executable = "adb"
    rig.device.shell.side_effect = lambda *_, operation, **__: "ready" if operation == "recording_ready" else ""
    def pull(args, operation, **kwargs):
        assert operation == "recording_pull"
        Path(args[2]).write_bytes(b"video")
    rig.device.run.side_effect = pull
    probe = Mock(return_value={"width": 90, "height": 160, "duration_seconds": 1.0, "frame_count": 10, "size_bytes": 5})
    monkeypatch.setattr(recording, "_probe_video", probe)
    return rig, fake, spawn, probe


def test_recording_does_not_hold_the_action_lock_and_is_idempotent(recorder):
    rig, proc, spawn, probe = recorder
    session = cli.Session(persistent=True)
    session.current = rig.phone
    def request(action, **params):
        return session.handle(json.dumps({"action": action, "params": params}))
    result = request("start_recording", max_seconds=20)["result"]
    ident = result["recording_id"]
    assert result == {"recording_id": ident, "serial": rig.phone.serial, "max_seconds": 20, "status": "recording"}
    argv = spawn.call_args.args[0]
    assert argv[:5] == ["adb", "-s", rig.phone.serial, "shell", "-tt"]
    assert ident in argv[5] and "--time-limit 20" in argv[5]
    assert request("start_recording")["error"]["code"] == "RECORDING_ACTIVE"
    assert request("stop_recording", recording_id="0"*32)["error"]["code"] == "RECORDING_NOT_FOUND"
    assert request("tap", x=7, y=11, expect={"package": "demo"})["ok"]
    rig.device.tap.assert_called_once_with(7, 11)
    result = request("stop_recording", recording_id=ident)["result"]
    assert result["status"] == "saved" and Path(result["path"]).read_bytes() == b"video"
    assert result["duration_seconds"] == 1.0
    assert request("stop_recording", recording_id=ident)["result"] == result
    session.close()
    assert proc.interrupts == 1 and probe.call_count == rig.device.run.call_count == 1
    assert proc.stdin.closed and proc.stdout.closed


def test_time_limit_does_not_require_interrupt_and_close_finalizes(recorder):
    rig, proc, spawn, probe = recorder
    session = cli.Session(persistent=True)
    session.current = rig.phone
    ident = rig.phone.start_recording(max_seconds=2)["recording_id"]
    proc.returncode = 0
    session.close()
    assert proc.interrupts == 0 and probe.called
    assert (rig.artifacts / f"recording-{ident}" / "capture.mp4").is_file()


def test_transient_pull_failure_keeps_remote_for_retry(recorder):
    rig, proc, spawn, probe = recorder
    ident = rig.phone.start_recording()["recording_id"]
    pull = rig.device.run.side_effect
    rig.device.run.side_effect = PhoneError("DEVICE_DISCONNECTED", "offline", retryable=True)
    with pytest.raises(PhoneError, match="offline"):
        rig.phone.stop_recording(recording_id=ident)
    assert not list(rig.artifacts.glob("recording-*"))
    assert not any(call.kwargs["operation"] == "recording_cleanup" for call in rig.device.shell.call_args_list)
    rig.device.run.side_effect = pull
    assert rig.phone.stop_recording(recording_id=ident)["status"] == "saved"
    assert proc.interrupts == 1 and probe.call_count == 1


def test_failed_start_is_cleaned_without_reporting_ready(recorder):
    rig, proc, spawn, probe = recorder
    proc.returncode = 1
    proc.stdout.write(b"screenrecord: encoder failed")
    proc.stdout.seek(0)
    with pytest.raises(PhoneError) as err:
        rig.phone.start_recording()
    assert err.value.code == "RECORDING_START_FAILED" and "encoder failed" in str(err.value)
    assert proc.stdin.closed and not rig.phone._recorder.active
    assert rig.device.shell.call_args.kwargs["operation"] == "recording_cleanup"


def test_stop_rejects_foreign_serial_without_switching_devices(recorder, monkeypatch):
    rig, proc, spawn, probe = recorder
    connect = Mock()
    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session(persistent=True)
    session.current = rig.phone
    ident = rig.phone.start_recording()["recording_id"]
    reply = session.handle(json.dumps({"action": "stop_recording", "serial": "other", "params": {"recording_id": ident}}))
    assert reply["error"]["code"] == "RECORDING_NOT_FOUND" and proc.interrupts == 0
    connect.assert_not_called()
    session.close()


def test_recording_rejects_one_shot_and_invalid_requests(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(cli, "connect_device", connect)
    session = cli.Session()
    assert session.handle('{"action":"start_recording"}')["error"]["code"] == "SESSION_REQUIRED"
    assert session.handle('{"action":"start_recording","params":{"max_seconds":181}}')["error"]["code"] == "INVALID_ARGUMENT"
    assert session.handle('{"action":"stop_recording","params":{"recording_id":"../x"}}')["error"]["code"] == "INVALID_ARGUMENT"
    connect.assert_not_called()


def test_stop_timeout_can_be_retried_without_second_interrupt(recorder):
    rig, proc, spawn, probe = recorder
    ident = rig.phone.start_recording()["recording_id"]
    wait = proc.wait
    def hang(timeout):
        raise subprocess.TimeoutExpired("adb", timeout)
    proc.wait = hang
    with pytest.raises(PhoneError) as err:
        rig.phone.stop_recording(recording_id=ident)
    assert err.value.code == "RECORDING_STOP_TIMEOUT" and err.value.retryable
    assert proc.stdin.getvalue() == b"\x03"
    rig.device.run.assert_not_called()
    proc.wait = wait
    assert rig.phone.stop_recording(recording_id=ident)["status"] == "saved"


def test_close_reports_remote_copy_if_disconnected(recorder, caplog):
    rig, proc, _, _ = recorder
    ident = rig.phone.start_recording()["recording_id"]
    rig.device.run.side_effect = PhoneError("DEVICE_DISCONNECTED", "offline")
    rig.phone.close()
    assert proc.stdin.closed and proc.stdout.closed
    assert f"/data/local/tmp/phone-automation-recording-{ident}/capture.mp4" in caplog.text
    assert not any(call.kwargs["operation"] == "recording_cleanup" for call in rig.device.shell.call_args_list)


def test_missing_probe_prevents_start_and_invalid_clip_is_not_published(recorder, monkeypatch):
    rig, proc, spawn, probe = recorder
    with monkeypatch.context() as local:
        local.setattr(recording.shutil, "which", lambda _: None)
        with pytest.raises(PhoneError) as err:
            rig.phone.start_recording()
    assert err.value.code == "FFPROBE_NOT_FOUND"
    spawn.assert_not_called()
    rig.device.shell.assert_not_called()
    ident = rig.phone.start_recording()["recording_id"]
    probe.side_effect = PhoneError("RECORDING_INVALID", "unreadable")
    with pytest.raises(PhoneError) as err:
        rig.phone.stop_recording(recording_id=ident)
    assert err.value.code == "RECORDING_INVALID"
    assert list(rig.artifacts.iterdir()) == []
    assert proc.stdin.closed and proc.stdout.closed
    rig.phone.close()


def test_stop_checks_final_file_and_does_not_overwrite_existing_output(recorder):
    rig, proc, spawn, probe = recorder
    ident = rig.phone.start_recording()["recording_id"]
    collision = rig.artifacts / f"recording-{ident}"
    collision.mkdir()
    existing = collision / "capture.mp4"
    existing.write_bytes(b"old")
    with pytest.raises(PhoneError) as error:
        rig.phone.stop_recording(recording_id=ident)
    assert error.value.code == "ARTIFACT_ERROR" and existing.read_bytes() == b"old"
    collision.rename(rig.artifacts / "previous")
    saved = rig.phone.stop_recording(recording_id=ident)
    Path(saved["path"]).unlink()
    with pytest.raises(PhoneError) as error:
        rig.phone.stop_recording(recording_id=ident)
    assert error.value.code == "ARTIFACT_ERROR"


def test_probe_real_mp4_and_rejects_truncated_header(tmp_path):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "fixture.mp4"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=size=96x64:rate=10:duration=1", "-c:v", "mpeg4", str(path)],
                   check=True, timeout=20)
    assert recording._probe_video(path, ffprobe) == {
        "width": 96, "height": 64, "duration_seconds": 1.0, "frame_count": 10, "size_bytes": path.stat().st_size,
    }
    path.write_bytes(path.read_bytes()[:32])
    with pytest.raises(PhoneError) as err:
        recording._probe_video(path, ffprobe)
    assert err.value.code == "RECORDING_INVALID"


def test_probe_rejects_midstream_cut_after_healthy_opening(tmp_path):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "faststart.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=25:duration=4",
                    "-c:v", "mpeg4", "-g", "5", "-movflags", "+faststart", str(path)],
                   check=True, timeout=20)
    assert recording._probe_video(path, ffprobe)["duration_seconds"] == 4
    intact = path.read_bytes()
    path.write_bytes(intact[:len(intact)*3//4])
    # The movie header and the first 16 video packets remain perfectly readable.
    opened = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#16",
                             "-count_frames", "-show_entries", "stream=nb_read_frames,nb_frames", "-of", "json",
                             str(path)], check=True, capture_output=True, timeout=20)
    stream = json.loads(opened.stdout)["streams"][0]
    assert not opened.stderr and int(stream["nb_read_frames"]) == 16 and int(stream["nb_frames"]) == 100
    with pytest.raises(PhoneError) as err:
        recording._probe_video(path, ffprobe)
    assert err.value.code == "RECORDING_INVALID"


def test_probe_rejects_index_disagreement_without_decoder_diagnostic(tmp_path, monkeypatch):
    metadata = {"format": {"format_name": "mov,mp4", "duration": "4.0"},
                "streams": [{"width": 96, "height": 64, "nb_read_frames": "99", "nb_frames": "100"}]}
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(metadata).encode(), b""))
    monkeypatch.setattr(recording.subprocess, "run", probe)
    with pytest.raises(PhoneError) as err:
        recording._probe_video(tmp_path / "short.mp4", "ffprobe", max_seconds=10)
    assert err.value.code == "RECORDING_INVALID"
    assert err.value.details == {"expected_frames": 100, "decoded_frames": 99}
    assert probe.call_args.kwargs["timeout"] == 50
