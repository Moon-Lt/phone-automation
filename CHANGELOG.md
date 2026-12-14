# Changelog

## 0.3.0rc3

- Require explicit device selection after a failed switch. Pin ADB, UIAutomator2 and recording to one server, include the endpoint in device identity and bound connection setup and protocol negotiation by the transport timeout.
- Preserve scoped labels and draft identity through focus, input and verification. Reject obscured controls and scroll results outside the selected container. Recheck frame guards, OCR uniqueness, native anchors and postconditions against fresh evidence.
- Add opt-in `set_text(recover_editor_popup=True)`. A recognized Android spelling popup permits at most one guarded Back. Verification requires the original editor window and never repeats the write.
- Record keyboard installation intent, protect keyboard changes made by the user and verify restoration of selected and enabled input methods.
- Return the original pending receipt for a concurrent duplicate with a matching reservation. Invalidate stale observations after reconnect and report after-action capture errors separately.
- Let `set_checked` verify an already satisfied control from one fresh observation when possible. Use `recheck=True` for a second observation. Add `--schema-compact` with local JSON Schema references alongside the expanded `--schema`.
- Rebuild damaged frame artifacts, verify MP4 digests on repeated stops and report unresolved recording or package-query cleanup through the CLI exit status.

See the [usage and test commands](README.en.md), [offline routing and storage checks](tests/test_session_safety.py) and [popup fixture checks](scripts/check_editor_popup.py).

## 0.3.0rc2

- Check available window and activity IDs across reference actions and frames. Keep conditional taps enabled during capture on supported devices. Expose `window_identity` and `observe(require_window=True)`.
- Recheck foreground ownership and touch coverage after capture. Revalidate the original editor before input fallback and readback.
- Reuse a verified, inactive input helper APK in Python context managers and JSONL sessions. Bind a fresh editor ticket and restore the keyboard per action. Preserve acknowledged dispatch in saved receipts when keyboard restoration fails.
- Reject duplicate keys, invalid Unicode and nonfinite input before dispatch. Isolate malformed JSONL rows, normalize integer-valued parameters and preserve dispatch fields on response encoding failures.
- Return a compact replacement whenever a delta saves no bytes. Keep vision handoffs and bounded diagnostics in one place in compact JSONL errors.
- Briefly reuse explicit vision misses within one wait or verification while the device, scene and query remain unchanged.

See the [acceptance report](verification/ACCEPTANCE.md), [device checks](tests/accept_device.py) and [benchmark](scripts/benchmark_device.py).

## 0.3.0rc1

- Add session-scoped native references, compact observations, deltas and Python `apply_delta`.
- Check foreground ownership, Android user, coverage and connection changes before dispatch. Combine window comparison and tap on supported single-display devices.
- Reject unverifiable editor conditions. Preserve dispatch receipts independently of optional screenshot failures.
- Add opt-in durable `operation_id` deduplication and offline receipt lookup using the original serial and artifacts directory.
- Recover a failed read once on the selected device. Expose `device_health` and hierarchy-independent wakeup.
- Reuse ADB protocol negotiation and RGB crops. Retry uncertain fast-region OCR at normal resolution.
- Extend real-device acceptance, failure injection and reproducible performance comparisons. See [verification](verification/ACCEPTANCE.md).

## v0.2.0

- Verify targeted text input against the latest observed field value when an app reformats it after submission. Discard cursor offsets captured for the previous value.
- Return a full-resolution frame from `read_ocr` so a subsequent tap can verify the same observation before dispatch.
- Set native checkable controls to a requested state with `set_checked`. The result reports whether a tap was required.
- Record short, silent Android demos with `start_recording` and `stop_recording` in a Python or JSONL session. Collect the verified MP4 from the task artifacts.

## v0.1.0

- Ship a shared Android automation runtime for the Python API, the JSON CLI, and persistent JSONL sessions.
- Read native controls through UIAutomator2 and resolve missing text with local OCR. Vision providers can receive a screenshot and a structured locating request.
- Support app discovery, native and scoped selectors, scrolling to a target, and opening resolved Android intents.
- Bind screenshot coordinates to a frame and optionally verify the active window and the target's native container before tapping.
- Bind selector-based text insertion and editor actions to the selected editor connection. Report dispatch status and check `expect` conditions after state-changing actions.
- Bundle the package-query DEX, the editor input APK, and a device acceptance fixture with their rebuild sources in the repository.
