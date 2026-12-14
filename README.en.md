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

Version 0.3.0rc3 uses ADB and UIAutomator2 without root access or an additional persistent server. For the commands below, activate the virtual environment or use its Python executable with `-m phone_automation` in place of `phone-automation`.

### Choosing a device

Use the top-level `serial` field when more than one device is attached. In a `--serve` session, bind explicitly before sending actions.

```json
{"action":"connect_device","serial":"USB_SERIAL"}
```

For an already paired wireless device, use `{"action":"connect_device","params":{"address":"192.0.2.8:37901"}}` with the phone's actual debugging address. If supplied together, `serial` and `params.address` must match. After a failed switch, implicit requests return `DEVICE_REBIND_REQUIRED`. Select a device again with its serial or wireless address. You can still list devices and look up receipts by explicit serial. Neither operation changes the binding.

The host ADB server defaults to `127.0.0.1:5037`. To select another server, set `ADB_SERVER_SOCKET=tcp:host:port` or use `ANDROID_ADB_SERVER_HOST` and `ANDROID_ADB_SERVER_PORT` before connecting. Conflicting settings and unsupported socket formats fail early. ADB commands, UI calls and recordings use the selected endpoint. Connection setup and protocol negotiation count against the transport timeout.

## Agent fast path

Keep one Python `Phone` instance or run `phone-automation --serve --artifacts run-42` for one UTF-8 JSON request and reply per line. After selecting the phone, send `{"action":"observe"}`. Pick a native control from `result.elements` and send its `ref` with the same `snapshot`. Reuse the action's `after` for the next decision when available.

Generate the expanded request schema with `phone-automation --schema`. Clients that resolve local JSON Schema Draft 2020-12 references can use `phone-automation --schema-compact` for a single line with shared `$defs` and `$ref` entries. These two flags and `--serve` are mutually exclusive. Both schemas describe the same requests.

This example assumes the bundled fixture displays **Idle**. Use a fresh run ID for each new task.

```python
from phone_automation import apply_delta, connect_device

with connect_device("USB_SERIAL", artifacts="run-42") as phone:
    page = phone.observe(require_window=True)
    start, = [row for row in page["elements"]
              if row.get("resource_id") == "dev.phoneautomation.fixture:id/advance"]
    result = phone.tap(
        ref=start["ref"], snapshot=page["snapshot"], response="delta",
        operation_id="run-42-start",
        expect={"element": {"resource_id": "dev.phoneautomation.fixture:id/status",
                            "text": "Ready"}, "changed": True},
    )
    print(result["status"], result["executed"])
    if result["after"] is not None:
        page = apply_delta(page, result["after"])
```

### References and window identity

`tap`, `scroll`, `set_checked`, `set_text`, `input_text` and `editor_action` accept a reference from the latest snapshot. Each checks the live target and available Android user, window and activity identifiers. A recreated window can invalidate a reference even if its contents look identical. Observe again after `STALE_SNAPSHOT` or `PAGE_CHANGED`. Use a selector with `within` for repeated cards.

By default, `observe` can return `window_identity=false` when Android omits the focused window ID or user. To require both, send `{"action":"observe","params":{"require_window":true}}`. Missing identifiers produce `WINDOW_IDENTITY_UNAVAILABLE`. The option applies to that observation. Check `window_identity` again before reusing an action's `after`.

On supported single-display devices, a reference tap combines the final window check and tap in one shell command, including with `capture=true`. Other paths use separate checks. Android can still change between a check and a write.

If a child button covers a parent card's tap point, target the intended control directly. Handles located by a scoped label retain that label when the runtime adds a resource ID. For `scroll_to`, specify `container` when there are multiple lists. A matching row under another window or behind the keyboard cannot establish success.

For a unique, unobstructed native switch on a settled page, `set_checked` can verify an already satisfied state from the first live observation. Use `recheck=true` to require another observation even on a match. An additional `expect` or `capture=true` also disables this shortcut. No click is needed when the state already matches.

```json
{"action":"set_checked","params":{"selector":{"resource_id":"dev.phoneautomation.fixture:id/toggle"},"checked":true,"recheck":true}}
```

### Applying updates

Reference actions default to `response="compact"`. Other mutations default to `"full"` and can request `"compact"`. Compact replies include the previous fingerprint and a new snapshot when available. Only reference actions accept `response="delta"`. To refresh without acting, call `phone.observe(format="delta", since=page["snapshot"])`.

The runtime returns a complete compact view when a delta would be as large or larger. Python's `apply_delta` handles both forms. For JSON clients, replace the whole view when `elements` is present. Otherwise require `base` to match your cached token, delete `removed` refs and replace or add whole `changed` rows by ref. Adopt the new `snapshot` in either case.

If `observation_invalidated=true`, the connection changed after the observation. Discard the old references and observe again. Compact and delta replies return `after=null`. A failure to capture the final screenshot appears in `capture_error` alongside the action outcome.

## Outcomes and recovery

For mutations, JSON `ok` is true only for `status="verified"`. Choose an `expect` that proves the intended result. A package name alone may already match before a tap.

| Status | Agent decision |
| --- | --- |
| `verified` | Continue if the observed condition establishes the task outcome. An already satisfied `set_checked` returns `executed=false`. |
| `observed_change` | A stable page change was observed. Check the intended effect. |
| `unverified` | Inspect the latest evidence and reconcile the outcome before another write. |
| `failed` | Check `error.code`, `executed` and `steps`. A postcondition can time out after dispatch. |

`executed` reports primary dispatch. `true` means acknowledged, `false` means no primary dispatch and `null` means uncertain. Check `steps` for preparatory actions such as focusing an editor. Never resend an uncertain mutation solely because an error says `retryable`.

### JSONL and diagnostics

Duplicate keys at any depth, malformed UTF-8, unpaired surrogates and nonfinite values produce `INVALID_JSON` before dispatch. The server continues with the next line. If a driver returns data that cannot be serialized, `RESPONSE_SERIALIZATION_FAILED` preserves available dispatch fields. Check the receipt before retrying.

For compact and delta failures, read the CLI's top-level `error.details` or Python's `result["error"]["details"]`. The CLI leaves `result.error.details` empty. Diagnostics retain the page fingerprint, up to five candidates and the vision request with its screenshot and frame when available. `truncated_fields` flags shortened labels and `ocr_sample_count` replaces raw OCR rows. For a verification timeout, look under `last_observation.details`. Request `response="full"` on the original action for detailed evidence.

### Lost replies

For deduplication, assign each logical mutation a unique `params.operation_id` of 1–128 characters. The runtime reserves the ID in `operations.sqlite3` before acting. Repeating the same request returns a reduced receipt with `replayed=true` and no page data. Changing the action or arguments, including snapshot or response mode, produces `OPERATION_CONFLICT`. The top-level `request_id` only correlates messages.

Query a receipt even while the phone is disconnected by supplying the original serial.

```json
{"action":"get_operation","serial":"USB_SERIAL","params":{"operation_id":"run-42-start"}}
```

Here `ok` means the lookup succeeded. Inspect `result.status` and `result.operation_state`. A `finished` receipt can record a failure. While another worker holds the device lock, a matching reservation can return the original `trace_id`, `operation_state="in_doubt"` and `executed=null`. Query it again after the worker finishes. Pending reservations never expire. After a crash or `journal_error`, check independent evidence of the effect before issuing a new write.

Deduplication survives restarts only with the same artifacts directory, journal, ADB server and device serial. Changing the server or switching from USB to a wireless serial creates a separate namespace. The default local server retains its existing receipt keys. The journal cannot guarantee exactly-once execution by the app.

The journal stores digests and receipt metadata, excluding raw arguments, screen content and step details. Protect the artifacts directory and API replies. Screenshots, recordings and UI text can contain sensitive data.

### Device readiness

`{"action":"device_health"}` reads the Android user, `awake`, `locked`, `secure` and `connection_epoch` over ADB. A null flag is unknown. Plain `{"action":"press_key","params":{"key":"WAKEUP"}}` wakes the display if needed and verifies wakefulness without UIAutomator2. It leaves the lock intact. Selected reads can recover once on the same device after a transient failure. Recovery invalidates old references. Stop if authorization or a secure unlock is required.

## Text input and keyboard cleanup

Use `set_text` to replace a whole value. A keyboard fallback requires a confirmed native rejection and a fresh match to the same editor. Scoped replacements fail if the fallback cannot preserve the container. Use targeted `input_text` for insertion or selection replacement. Only these two actions accept `expect.editor`. For `set_text`, the expected text must equal the complete replacement. Selection checks require targeted `input_text` and both UTF-16 offsets.

Targeted `input_text` and `editor_action` use the bundled temporary keyboard. Each operation checks the Android user, binds the focused editor with a fresh single-use ticket and checks the draft again before committing. A focus tap can succeed even if the subsequent commit is blocked. Check `steps` and `executed` separately. With no explicit target, the runtime rechecks the focused field before keyboard input. For repeated fields, include a stable `within` selector. If the original field disappears, a previously ambiguous ID alone cannot establish a successful write.

A Python `with connect_device(...) as phone:` block or a `--serve` session can retain the verified, inactive helper APK between calls. Standalone calls clean up after each operation. The runtime records installation intent before installing, checks for a changed keyboard selection and verifies restoration of the selected and enabled input methods. Normal exit removes the session's own installation. If ownership is uncertain after interruption, inspect the helper on `IME_PACKAGE_CONFLICT`. On `IME_RESTORE_FAILED`, check the keyboard and field before further input. An acknowledged commit keeps `executed=true` in the result and any saved receipt.

### Recovering an Android spelling popup

By default, `set_text` leaves popups alone. Enable `recover_editor_popup` only where a single Back action is acceptable after a write.

```json
{"action":"set_text","params":{"selector":{"resource_id":"dev.phoneautomation.fixture:id/query"},"text":"case_AB","recover_editor_popup":true,"operation_id":"run-42-query"}}
```

After an acknowledged write, the runtime briefly watches for a narrow Android suggestion window hiding the editor. It checks the Android user, app, activity instance and known suggestion controls, then rechecks the focused window before sending Back at most once. Only the original window can supply the final field value and requested evidence. `editor_window_restored=true` reports the window's return. Check `status` for the write outcome. On `EDITOR_WINDOW_CHANGED`, inspect the screen and receipt. Recovery never resubmits the text.

## Compatibility and visual input

- Existing selectors and `get_page_state(window="active", format="shared")` remain available. Frames bind the ADB endpoint, serial and available Android user, window and activity IDs. Recapture an older frame if it returns `PAGE_CHANGED`.
- Within one element wait or verification, the runtime can reuse an explicit `None` from the vision provider for up to four seconds while the device session, page, pixels, query and candidates match. A changed observation invalidates the miss. Provider errors and low-confidence responses are never cached.
- When tapping a word from `read_ocr`, use its centre in the original PNG coordinates and pass the returned `frame`. Add a native `frame_guard` to constrain the tap to an element or container. To bind a screenshot to the active window's hierarchy, use `get_screen(strict_page=True)`. The runtime checks both guards again when it reads all windows before the tap.
- For automated visual lookup, the runtime checks OCR bounds, uniqueness in the original search area and any native anchors again before dispatch. Verification rechecks conditions together after visual lookup or native field readback. With `--fast-region-ocr`, a cropped lookup tries a 384-pixel detector size first. A missing label or single match below 0.90 confidence triggers a normal-resolution pass on the same crop.

### Artifacts and recordings

Fresh captures replace damaged cached images or metadata atomically. If a frame is unavailable, recapture before using its coordinates. For silent MP4 capture, call `start_recording(max_seconds=60)` and pass its `recording_id` to `stop_recording` in the same Python or JSONL session. The CLI requires `--serve`. Recording requires Android's `screenrecord` and `ffprobe` on the host PATH.

Stop explicitly to obtain the verified path and `sha256`. A repeated stop checks the file's size and digest. If the clip was saved but device cleanup failed, inspect `cleanup_error` and `remote_dir`. The session retries cleanup on close. If finalization fails at EOF, the CLI logs the remote path and leaves the device copy for recovery. Unresolved cleanup failures set a nonzero exit status without adding a JSONL row.

Agents that support skills can use [SKILL.md](SKILL.md). The full action table, wireless setup, and editor input behavior are documented in the [Chinese README](README.md).

## Device demonstration

The included test app draws `ORBIT` on a Canvas. On a USB-connected Android 12 phone, the runtime located the label with OCR, tapped it, and read back the `Canvas pressed` state. The same session covered native controls, text input, scrolling, an offline WebView, and handoff to an external vision provider interface. [Acceptance report and screenshots](verification/ACCEPTANCE.md)

## Development

```sh
python -m pip install -e ".[test]"
python -m pytest -q
```

The tests above run offline. For [physical-device acceptance](tests/accept_device.py) and [editor popup checks](scripts/check_editor_popup.py), use an idle, unlocked test phone. Both commands temporarily install the fixture and interact with the main display. The recording checks require `ffmpeg` and `ffprobe` on PATH.

```sh
python tests/accept_device.py --serial USB_SERIAL --output artifacts/acceptance.json
python scripts/check_editor_popup.py --serial USB_SERIAL --output artifacts/popups.json
```

For a comparison of native taps with fresh observations and reused replies, see [the device benchmark](scripts/benchmark_device.py) and run `python scripts/benchmark_device.py --help`. [Release history](CHANGELOG.md)
