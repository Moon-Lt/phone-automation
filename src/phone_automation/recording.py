"""One short, silent Android screen recording per Phone session."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from uuid import uuid4

from .adb import adb_cli_env, adb_failure
from .errors import PhoneError, log


@dataclass
class Recording:
    id: str
    remote_dir: str
    process: subprocess.Popen
    max_seconds: int
    interrupted: bool = False

    @property
    def remote_video(self):
        return self.remote_dir + "/capture.mp4"


def _probe_video(path, ffprobe, max_seconds=180):
    # A faststart MP4 can retain its entire index after the end of mdat is lost.
    # Count decoded video frames to EOF, keeping the probe's JSON size constant.
    result = subprocess.run(
        [ffprobe, "-v", "error", "-err_detect", "explode", "-select_streams", "v:0", "-count_frames",
         "-show_entries", "format=format_name,duration:stream=width,height,nb_frames,nb_read_frames",
         "-of", "json", str(path)], capture_output=True, check=False, timeout=30 + 2 * max_seconds,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or result.stderr.strip():
        raise PhoneError("RECORDING_INVALID", "ffprobe reported an error while decoding the recording.")
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        duration = float(data["format"]["duration"])
        width, height = int(stream["width"]), int(stream["height"])
        frames = int(stream["nb_read_frames"])
        declared = stream.get("nb_frames")
        if ("mp4" not in data["format"]["format_name"].split(",") or not math.isfinite(duration)
                or duration <= 0 or min(width, height, frames) <= 0):
            raise ValueError("Missing MP4 video metadata")
        if declared not in (None, "N/A") and int(declared) != frames:
            raise PhoneError("RECORDING_INVALID", "The number of decoded frames differs from the MP4 index.",
                             expected_frames=int(declared), decoded_frames=frames)
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        raise PhoneError("RECORDING_INVALID", "The recording has no readable MP4 video or duration.") from exc
    return {"duration_seconds": duration, "width": width, "height": height, "frame_count": frames,
            "size_bytes": path.stat().st_size}


def _digest(path):
    """Read large recordings incrementally, including on Python 3.10."""
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class Recorder:
    def __init__(self, device, artifacts):
        self.device = device
        self.artifacts = artifacts
        self.active = None
        self.saved = {}
        self._pending_cleanup = set()
        self.lock = RLock()

    def _remove_remote(self, directory):
        # Both names are ours. Leave any unexpected files alone.
        try:
            self.device.shell("sh", "-c", f"rm -f {directory}/capture.mp4 && "
                              f"{{ [ ! -d {directory} ] || rmdir {directory}; }}",
                              operation="recording_cleanup", timeout=3)
            self._pending_cleanup.discard(directory)
        except PhoneError as exc:
            self._pending_cleanup.add(directory)
            log.warning("Could not clean up recording on %s at %s: %s", self.device.serial, directory, exc)
            return PhoneError("RECORDING_CLEANUP_FAILED", "Could not remove the remote recording.",
                              serial=self.device.serial, remote_dir=directory, cause=exc.code, retryable=True)

    def start(self, max_seconds):
        with self.lock:
            if self.active:
                raise PhoneError("RECORDING_ACTIVE", "Stop the current recording before starting another.",
                                 recording_id=self.active.id)
            if not shutil.which("ffprobe"):
                raise PhoneError("FFPROBE_NOT_FOUND", "Install FFmpeg and add ffprobe to PATH to verify recordings.")
            ident = uuid4().hex
            directory = f"/data/local/tmp/phone-automation-recording-{ident}"
            self.device.shell("mkdir", "-m", "700", directory, operation="recording_prepare")
            # Force one remote PTY even when Python has pipes for stdin/stdout.
            # Its interrupt targets this screenrecord only, including on Windows.
            command = (f"stty isig intr '^C' && exec screenrecord --time-limit {max_seconds} "
                       f"{directory}/capture.mp4")
            try:
                process = subprocess.Popen([self.device.adb.executable, "-s", self.device.serial, "shell", "-tt", command],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           env=adb_cli_env(self.device.adb),
                                           bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                self._remove_remote(directory)
                raise PhoneError("ADB_UNAVAILABLE", str(exc)) from exc
            recording = Recording(ident, directory, process, max_seconds)
            try:
                self._wait_ready(recording)
            except BaseException:
                self._release_process(recording)
                self._remove_remote(directory)
                raise
            self.active = recording
            return {"recording_id": ident, "serial": self.device.serial, "status": "recording",
                    "max_seconds": max_seconds}

    def _wait_ready(self, recording):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if recording.process.poll() is not None:
                diagnostic = recording.process.stdout.read(1000).decode("utf-8", "replace").strip()
                reason = adb_failure(diagnostic)
                if reason.code != "ADB_ERROR":
                    raise reason
                raise PhoneError("RECORDING_START_FAILED", diagnostic or "screenrecord exited before creating a video.")
            # screenrecord creates an empty file before it configures the codec.
            # Wait for the muxer to write rather than treating process creation as readiness.
            ready = self.device.shell("sh", "-c", f"if [ -s {recording.remote_video} ]; then echo ready; fi",
                                      operation="recording_ready", timeout=3)
            if ready == "ready" and recording.process.poll() is None:
                return
            time.sleep(.1)
        raise PhoneError("RECORDING_START_FAILED", "The screen recorder did not produce data before the startup timeout.")

    @staticmethod
    def _interrupt(recording):
        if recording.process.poll() is None and not recording.interrupted:
            try:
                recording.process.stdin.write(b"\x03")
            except (BrokenPipeError, OSError):
                pass  # The time limit or a disconnect can race with stop.
            recording.interrupted = True

    def _release_process(self, recording):
        self._interrupt(recording)
        try:
            recording.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            # Only the host-side adb child is ours to terminate. The remote
            # recorder has its own hard time limit if transport was lost.
            recording.process.kill()
            recording.process.wait(timeout=3)
        finally:
            recording.process.stdin.close()
            recording.process.stdout.close()

    def stop(self, ident):
        with self.lock:
            if ident in self.saved:
                result = self.saved[ident]
                path = Path(result["path"])
                try:
                    if (path.is_symlink() or not path.is_file() or path.stat().st_size != result["size_bytes"]
                            or _digest(path) != result["sha256"]):
                        raise OSError("Recording changed.")
                except OSError as exc:
                    raise PhoneError("ARTIFACT_ERROR", "The saved recording is unavailable or its contents changed.",
                                     path=str(path)) from exc
                return result.copy()
            r = self.active
            if not r or r.id != ident:
                raise PhoneError("RECORDING_NOT_FOUND", "No such recording in this device session.")
            self._interrupt(r)
            try:
                r.process.wait(timeout=8)
            except subprocess.TimeoutExpired as exc:
                raise PhoneError("RECORDING_STOP_TIMEOUT", "Waiting for screenrecord to finish.",
                                 recording_id=ident, retryable=True) from exc
            # No longer need the adb pipes, even if the transfer or verification
            # fails. The finalized remote file stays available for a retry.
            self._release_process(r)
            try:
                output = self._collect(r)
            except subprocess.TimeoutExpired as exc:
                raise PhoneError("RECORDING_VERIFY_TIMEOUT", "Timed out while decoding the full recording.",
                                 recording_id=ident, retryable=True) from exc
            except OSError as exc:
                raise PhoneError("RECORDING_SAVE_FAILED", str(exc), recording_id=ident, retryable=True) from exc
            if r.process.returncode:
                output.update(warning="The adb recorder exited abnormally; the recovered clip may end early.",
                              recorder_exit_code=r.process.returncode)
            self.active = None
            if failure := self._remove_remote(r.remote_dir):
                output.update(cleanup_error=failure.code, remote_dir=r.remote_dir)
            self.saved[ident] = output
            return output.copy()

    def _collect(self, recording):
        probe = shutil.which("ffprobe")
        if not probe:
            raise PhoneError("FFPROBE_NOT_FOUND", "Restore ffprobe to PATH and retry stop_recording.", retryable=True)
        self.artifacts.mkdir(parents=True, exist_ok=True)
        destination = self.artifacts / f"recording-{recording.id}"
        if destination.exists():
            raise PhoneError("ARTIFACT_ERROR", "Recording output already exists.", path=str(destination))
        with TemporaryDirectory(prefix=".recording-", dir=self.artifacts) as temp:
            stage = Path(temp) / "result"
            stage.mkdir()
            clip = stage / "capture.mp4"
            self.device.run(["pull", recording.remote_video, str(clip)], "recording_pull", timeout=60)
            metadata = _probe_video(clip, probe, recording.max_seconds)
            metadata["sha256"] = _digest(clip)
            stage.rename(destination)
        return {"recording_id": recording.id, "serial": self.device.serial, "status": "saved",
                "path": str(destination / "capture.mp4"), **metadata}

    def close(self) -> PhoneError | None:
        """Preserve best-effort Python cleanup and let the CLI report an incomplete exit."""
        with self.lock:
            failure = None
            r = self.active
            if r:
                try:
                    self.stop(r.id)
                except PhoneError as exc:
                    # Leave the device copy available for manual recovery if
                    # closing the session could not deliver a verified file.
                    log.warning("Recording %s on %s remains at %s: %s", r.id, self.device.serial, r.remote_video, exc)
                    self._release_process(r)
                    self.active = None
                    failure = PhoneError("RECORDING_FINALIZE_FAILED", "Could not collect a verified recording.",
                                         serial=self.device.serial, recording_id=r.id, remote_video=r.remote_video,
                                         cause=exc.code)
            # Retry only files we have already saved or whose startup failed.
            # Never delete an uncollected clip during shutdown.
            for directory in tuple(self._pending_cleanup):
                failure = self._remove_remote(directory) or failure
            return failure
