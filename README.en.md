# Phone Automation

[简体中文](README.md)

Phone Automation gives computer agents a Python API and a JSON command line for inspecting and operating an Android device over ADB. It reads native controls with UIAutomator2, uses local RapidOCR for text missing from the control tree, and checks the resulting screen or field after an action.

## Quick start

Use Python 3.10 or later and Android SDK Platform-Tools on your PATH. Enable USB debugging on the Android device and approve the computer when prompted. Run these commands from the repository root.

```sh
python -m venv .venv
.venv/bin/python -m pip install .
adb devices -l
printf '%s\n' '{"action":"list_devices"}' | .venv/bin/python -m phone_automation
```

On Windows, use PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
adb devices -l
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'{"action":"list_devices"}' | .\.venv\Scripts\python.exe -m phone_automation
```

Send `{"action":"get_page_state","params":{"window":"active","format":"shared"}}` to inspect the active window. Include the top-level `serial` field when choosing among multiple devices. A downloaded wheel can be installed with `python -m pip install ./phone_automation-0.2.0-py3-none-any.whl`.

## Agent integration

- `phone-automation --schema` prints the request schema. `phone-automation --serve` reads and writes one JSON object per line and keeps the device session open.
- Use `within` to identify the card containing a repeated label. Screenshot-based taps can carry a `frame` and an optional native `frame_guard`.
- Provide an `expect` condition to confirm an action, such as a control becoming visible or a field containing the requested text. An action whose dispatch was acknowledged can still have an unconfirmed result.
- Use `--artifacts <path>` to choose where screenshots, frame metadata and recordings are saved.
- Use the `frame` returned by `read_ocr` with a tap at the centre of the chosen OCR bounds. Coordinates refer to the original PNG.
- Use `set_checked` with a native selector and a boolean `checked` value. A matching state returns `verified` with `executed: false`. A change requires one tap and a successful readback.
- In a persistent JSONL session or on one Python `Phone` instance, call `start_recording(max_seconds=60)`, perform the actions, and pass its `recording_id` to `stop_recording`. The result includes the silent MP4 path, duration, dimensions and file size. Recording requires Android's `screenrecord` and `ffprobe` on the host PATH.

The same runtime is available from Python.

```python
from phone_automation import connect_device

with connect_device() as phone:
    page = phone.get_page_state(window="active", format="shared")
    print(page)
```

Agents that support skills can use [SKILL.md](SKILL.md). The full action table, wireless setup, and editor input behavior are documented in the [Chinese README](README.md).

## Device demonstration

The included test app draws `ORBIT` on a Canvas. On a USB-connected Android 12 phone, the runtime located the label with OCR, tapped it, and read back the `Canvas pressed` state. The same session covered native controls, text input, scrolling, an offline WebView, and handoff to an external vision provider interface. [Acceptance report and screenshots](verification/ACCEPTANCE.md)

## Development

```sh
python -m pip install -e ".[test]"
python -m pytest -q
```

To run the physical-device acceptance suite against the bundled fixture, use `python tests/accept_device.py --serial USB_SERIAL`. The script installs the fixture temporarily and interacts with the device's main display. [Release history](CHANGELOG.md)
