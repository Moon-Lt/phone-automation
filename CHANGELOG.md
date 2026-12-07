# Changelog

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
