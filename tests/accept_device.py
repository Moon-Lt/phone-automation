"""Run the fixture acceptance checks on a selected physical Android device."""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageChops, ImageStat

from phone_automation import PhoneError, apply_delta, connect_device
from phone_automation.actions import default_artifacts
from phone_automation.adb import IME
from phone_automation.models import center

PKG = "dev.phoneautomation.fixture"
FIXTURE = Path(__file__).resolve().parent / "fixture" / "fixture.apk"
CASES = ["Connect to physical device", "Read device information", "Read native UI hierarchy",
         "Locate and tap native button", "Locate editor and enter Unicode text", "Swipe scrollable list",
         "Escalate from a stable hierarchy with absent canvas text", "Recognize OCR word and screen coordinates",
         "Dispatch ADB tap at the resolved target", "Verify before/after state and screenshot evidence",
         "Set a native checkbox twice and verify actual change count", "Record an OCR frame tap on the fixture",
         "Verify app-formatted input against its resulting value"]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def verified(result):
    check(result["success"] is True and result["executed"] is True,
          f"{result['action']}: {result['status']}, {result['error']}")
    return result


def check_checkbox(phone):
    selector = {"resource_id": PKG + ":id/toggle"}
    count_id = PKG + ":id/toggle_count"
    phone.find_element(resource_id=count_id, text="Changes: 0")
    evidence = []
    for desired, executed, changes in [(True, True, 1), (True, False, 1), (False, True, 2)]:
        result = phone.set_checked(selector=selector, checked=desired)
        check(result["status"] == "verified" and result["executed"] is executed, str(result["error"]))
        check(phone.find_element(**selector).element.checked is desired, "Unexpected native checked value")
        phone.find_element(resource_id=count_id, text=f"Changes: {changes}")
        evidence.append({"desired": desired, "executed": executed, "changes": changes, "trace": result["trace_id"]})
    return evidence


def check_recorded_transition(path, screenshots, bounds):
    """Compare two decoded MP4 frames with the real before/after status label."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_frames", "-show_entries",
         "frame=media_type,best_effort_timestamp_time:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, check=True, timeout=60)
    check(not probe.stderr, "ffprobe reported errors while reading the fixture recording")
    data = json.loads(probe.stdout)
    video, = [s for s in data["streams"] if s["codec_type"] == "video"]
    audio_count = sum(s["codec_type"] == "audio" for s in data["streams"])
    times = [float(f["best_effort_timestamp_time"]) for f in data["frames"] if f["media_type"] == "video"]
    check(audio_count == 0 and len(times) >= 2, "Expected a silent MP4 with multiple video frames")
    # Use presentation time, not a constant FPS: screenrecord can emit variable-rate video.
    indices = [min(range(len(times)), key=lambda i: abs(times[i] - t))
               for t in (times[0] + .3, times[-1] - .3)]
    check(indices[0] < indices[1], "Recording contains too few distinct presentation times")
    video_size = (video["width"], video["height"])
    reference = []
    for state in ("before", "after"):
        with Image.open(screenshots[state]) as screen:
            left, top, right, bottom = (round(edge * video_size[i % 2] / screen.size[i % 2])
                                        for i, edge in enumerate(bounds))
            reference.append(screen.convert("L").resize(video_size, Image.Resampling.LANCZOS)
                             .crop((left, top, right, bottom)))
    w, h = reference[0].size
    check(reference[1].size == (w, h) and min(w, h) > 0, "Status label bounds changed size")
    filters = (f"select='eq(n,{indices[0]})+eq(n,{indices[1]})',format=gray,"
               f"crop={w}:{h}:{left}:{top}")
    frames = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                             "-vf", filters, "-fps_mode", "passthrough", "-frames:v", "2",
                             "-f", "rawvideo", "pipe:1"], capture_output=True, check=True, timeout=60).stdout
    check(len(frames) == 2*w*h, "Could not decode the two requested status label crops")
    # Only compare pixels distinguishing the two words, so background area cannot inflate a match.
    difference = ImageChops.difference(*reference)
    mask = difference.point(lambda value: 255 if value >= 32 else 0)
    check(mask.getbbox() is not None, "Status references show no distinct transition")
    contrast = ImageStat.Stat(difference, mask).mean[0]
    errors = []
    for i, expected in enumerate(reference):
        crop = Image.frombytes("L", (w, h), frames[i*w*h:(i+1)*w*h])
        errors.append(ImageStat.Stat(ImageChops.difference(crop, expected), mask).mean[0])
    check(max(errors) < contrast / 2, f"Recorded frames did not reproduce Ready -> Canvas pressed: {errors}")
    return {"frame_count": len(times), "audio_tracks": audio_count, "sample_times": [times[i] for i in indices],
            "status_bounds_in_video": [left, top, right, bottom], "reference_contrast": round(contrast, 2),
            "frame_errors": [round(e, 2) for e in errors]}


def record_canvas_tap(phone, output_dir):
    status_id = PKG + ":id/status"
    ready = {"resource_id": status_id, "text": "Ready"}
    pressed = {"resource_id": status_id, "text": "Canvas pressed"}
    verified(phone.tap(selector={"resource_id": PKG + ":id/advance"}, expect={"element": ready}))
    with phone:
        check(phone.get_current_app()["package"] == PKG, "Fixture must be foreground before recording")
        started = phone.start_recording(max_seconds=60)
        recording_id = started["recording_id"]
        try:
            time.sleep(1)
            ocr = phone.read_ocr()
            words = [word for word in ocr["elements"] if word["text"] == "ORBIT"]
            check(len(words) == 1, "Expected one ORBIT OCR label in the recording")
            x, y = center(words[0]["bounds"])
            result = verified(phone.tap(x=x, y=y, frame=ocr["frame"], expect={"element": pressed}, capture=True))
            time.sleep(1)
            check(phone.get_current_app()["package"] == PKG, "Fixture left the foreground during recording")
        finally:
            saved = phone.stop_recording(recording_id=recording_id)
        check(saved["status"] == "saved", "No finalized recording")
        repeated = phone.stop_recording(recording_id=recording_id)
        check(repeated["status"] == "saved" and repeated["path"] == saved["path"], "Repeated stop lost the MP4")
    path = Path(saved["path"]).resolve(strict=True)
    check(path.suffix.lower() == ".mp4" and path.stat().st_size == saved["size_bytes"] > 0,
          "Recorded file does not match the receipt")
    check(saved["duration_seconds"] >= 1.5 and min(saved["width"], saved["height"]) > 0,
          "Expected a recording of both fixture states")
    status_nodes = [next(e for e in result[s]["elements"] if e["resource_id"] == status_id)
                    for s in ("before", "after")]
    check([e["text"] for e in status_nodes] == ["Ready", "Canvas pressed"], "Unexpected fixture status evidence")
    check(status_nodes[0]["bounds"] == status_nodes[1]["bounds"], "Status label moved during tap")
    pixels = check_recorded_transition(path, result["screenshots"], status_nodes[0]["bounds"])
    return {"path": path.relative_to(output_dir).as_posix(), "size_bytes": saved["size_bytes"],
            "duration_seconds": saved["duration_seconds"], "width": saved["width"], "height": saved["height"],
            "sha256": sha256(path.read_bytes()).hexdigest(), "repeated_stop_same_file": True,
            "trace": result["trace_id"], "ocr_text": words[0]["text"], "ocr_bounds": words[0]["bounds"],
            "tap_point": [x, y], "expected_transition": ["Ready", "Canvas pressed"], "decoded_video": pixels,
            "screenshots": {k: Path(v).resolve().relative_to(output_dir).as_posix()
                            for k, v in result["screenshots"].items()}}


def check_formatted_input(phone):
    phone.device.shell("am", "start", "-S", "-W", "-n", PKG + "/.Main", "--ez", "format_number", "true")
    selector = {"resource_id": PKG + ":id/query"}
    phone.wait_for_element(**selector)
    result = verified(phone.input_text("1234", selector=selector, expect={"editor": {"text": "12-34"}}))
    phone.find_element(**selector, text="12-34")
    return {"sent": "1234", "observed": "12-34", "trace": result["trace_id"],
            "text_verification": result["text_verification"]}


def check_agent_runtime(phone):
    """Observe, act, reconcile and intentionally invalidate a live reference."""
    def restart():
        phone.device.shell("am", "start", "-S", "-W", "-n", PKG + "/.Main")
        phone.wait_for_element(resource_id=PKG + ":id/toggle", timeout=10)
        check(phone.get_current_app()["package"] == PKG, "Fixture must own the foreground.")

    def target(observation, resource):
        row, = [e for e in observation["elements"] if e.get("resource_id") == PKG + ":id/" + resource]
        return {"snapshot": observation["snapshot"], "ref": row["ref"]}

    restart()
    health = phone.device_health()
    check(health["state"] == "device" and health["awake"] is not False, "Unexpected device state.")
    first = phone.observe()
    checked = {"attributes": {"selector": {"resource_id": PKG + ":id/toggle"}, "values": {"checked": True}}}
    protections = {}
    if first["window_identity"]:
        # Same foreground name and same layout, but Android allocated another window.
        cases = (
            ("tap", "toggle", {"expect": checked}),
            ("tap", "toggle", {"capture": True, "expect": checked}),
            ("set_checked", "toggle", {"checked": True}),
            ("set_text", "query", {"text": "stale-test"}),
            ("input_text", "query", {"text": "stale-test"}),
            ("editor_action", "query", {"action": "search"}),
            ("scroll", "rows", {"direction": "down"}),
        )
        for action, resource, options in cases:
            saved = phone.observe(require_window=True)
            old = target(saved, resource)
            original = phone.runtime.snapshots.latest.summary
            restart()
            live = phone.perception.ui.read()
            check(live.display.window_id != original["window_id"], "Android did not recreate the window.")
            check(live.fingerprint == original["fingerprint"], "Fixture layout changed on restart.")
            stale = phone.execute_action(action, **old, **options)
            check(stale["executed"] is False and stale["error"]["code"] in {"PAGE_CHANGED", "STALE_SNAPSHOT"},
                  f"A {action} reference survived fixture window replacement.")
            check(not any(step["acknowledged"] is not False for step in stale["steps"]),
                  f"{action} sent a preparatory step using a stale reference.")
            after = phone.perception.ui.read()
            check(after.fingerprint == live.fingerprint, f"Stale {action} changed the fixture.")
            phone.find_element(resource_id=PKG + ":id/toggle_count", text="Changes: 0")
            name = "tap_capture" if options.get("capture") else action
            protections[name] = stale["error"]["code"]
        rejected = protections["tap"]
    else:
        rejected = "window_signature_unavailable"

    previous = phone.observe()
    options = dict(**target(previous, "toggle"), operation_id=uuid4().hex, response="delta", expect=checked)
    result = verified(phone.tap(**options))
    current = apply_delta(previous, result["after"])
    check(any(e.get("text") == "Changes: 1" for e in current["elements"]), "Delta missed the change count.")
    duplicate = phone.tap(**options)
    receipt = phone.get_operation(options["operation_id"])
    check(duplicate == receipt and receipt["replayed"] and receipt["trace_id"] == result["trace_id"],
          "Duplicate delivery did not replay the original receipt.")
    phone.find_element(resource_id=PKG + ":id/toggle_count", text="Changes: 1")
    noop = phone.set_checked(**target(current, "toggle"), checked=True)
    check(noop["success"] and not noop["executed"], "set_checked reference should be a no-op.")
    stale = target(noop["after"], "toggle")
    phone.perception.ui.reset()
    refused = phone.tap(**stale, expect=checked)
    check(not refused["executed"] and refused["error"]["code"] == "STALE_SNAPSHOT", "Reset retained a stale snapshot.")
    refreshed = phone.observe()
    write = verified(phone.set_text("Agent 42", **target(refreshed, "query")))
    check(write["text_verification"]["matched"], "Could not verify the editor by reference.")
    phone.find_element(resource_id=PKG + ":id/toggle_count", text="Changes: 1")
    return {"window_replaced": rejected, "stale_reference_checks": protections,
            "tap_method": result["steps"][0].get("method", "tap"),
            "verified_changes_after_duplicate": 1, "receipt_replayed": True, "checked_noop": True,
            "post_reset": refused["error"]["code"], "editor_verified": True}


def check_jsonl_cleanup(phone, artifacts):
    """One child process, invalid rows, two fresh tickets and a clean EOF."""
    from phone_automation.bound_input import PACKAGE

    dev = phone.device
    user = dev.current_user()

    def state():
        ime = dev.shell("settings", "--user", user, "get", "secure", "default_input_method")
        helper = dev.shell("pm", "list", "packages", "--user", user, PACKAGE)
        enabled = dev.shell("ime", "list", "-s")
        return ime, helper, sorted(enabled.splitlines())

    check(dev.display().shows_package(PKG), "Fixture must own the foreground.")
    before = state()
    edit = {"resource_id": PKG + ":id/query"}
    insert = {"action": "input_text", "params": {"text": "42", "selector": edit,
              "operation_id": uuid4().hex, "expect": {"editor": {"text": "42"}}}}
    rows = [
        {"action": "connect_device", "serial": dev.serial},
        b'{"action":"device_health","request_id":"\xff"}',
        b'{"action":"device_health","params":{},"params":{}}',
        {"action": "set_text", "params": {"selector": edit, "text": ""}},
        insert, insert,
        {"action": "editor_action", "params": {"selector": edit, "action": "search",
            "expect": {"element": {"resource_id": PKG + ":id/status", "text": "Editor action 3"}}}},
    ]
    payload = b"".join((row if isinstance(row, bytes) else json.dumps(row).encode()) + b"\n" for row in rows)
    run = subprocess.run([sys.executable, "-m", "phone_automation", "--serve", "--artifacts", str(artifacts)],
                         input=payload, capture_output=True, check=True, timeout=100)
    replies = [json.loads(line) for line in run.stdout.splitlines()]
    check(len(replies) == len(rows), "The JSONL process lost a reply.")
    check(all(reply["error"]["code"] == "INVALID_JSON" for reply in replies[1:3]), "Bad request accepted.")
    check(all(replies[i]["ok"] for i in (0, 3, 4, 5, 6)),
          f"Agent session failed: {[(r.get('error') or {}).get('code') for r in replies]}")
    check(replies[5]["result"]["replayed"] and replies[5]["trace_id"] == replies[4]["trace_id"],
          "Repeated insert was not deduplicated.")
    check(before == state(), "Keyboard, enabled methods or helper package not restored at EOF.")
    check(phone.find_element(**edit).element.text == "42", "Unexpected text after repeated insert.")
    return {"invalid_rows_rejected": 2, "single_insert_verified": True, "editor_action_verified": True,
            "keyboard_and_packages_restored": True}


def run(serial, output):
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "fixture": PKG,
              "apk_sha256": sha256(FIXTURE.read_bytes()).hexdigest(),
              "versions": {p: version(p) for p in ("uiautomator2", "rapidocr-onnxruntime", "onnxruntime")},
              "checks": [{"number": n, "name": title, "status": "not_run"} for n, title in enumerate(CASES, 1)],
              "cleanup": {}}
    def passed(n, **evidence):
        report["checks"][n-1].update(status="passed", evidence=evidence)
        print(f"PASS {n}. {CASES[n-1]}", flush=True)

    dev = None
    installed = was_asleep = False
    original_ime = helper_present = None
    stage = 1
    try:
        screenshots = output.parent / f"{output.stem}-screens"
        phone = connect_device(serial, artifacts=screenshots)
        dev = phone.device
        check(not serial.startswith("emulator-") and dev.shell("getprop", "ro.kernel.qemu") != "1" and
              dev.shell("getprop", "ro.boot.qemu") != "1", "Physical-device acceptance excludes emulators.")
        passed(1, transport="ADB", adb=dev.adb.run(["version"], "adb_version").decode().splitlines()[1])
        stage = 2
        info = phone.get_device_info()
        info.pop("serial", None)
        check(info["model"] and info["android_version"] and min(info["screen_size"]) > 0, str(info))
        passed(2, **info)
        stage = 3
        check(f"package:{PKG}" not in dev.shell("pm", "list", "packages", PKG).splitlines(),
              f"The test fixture {PKG} already exists on this device. Choose a clean test device.")
        original_ime = dev.shell("settings", "get", "secure", "default_input_method")
        helper_present = bool(dev.shell("pm", "list", "packages", IME.split("/")[0]))
        power = dev.shell("dumpsys", "power")
        was_asleep = bool(re.search(r"mWakefulness=(?:Asleep|Dozing)", power))
        if was_asleep:
            dev.key("WAKEUP")
            time.sleep(0.5)
        policy = dev.shell("dumpsys", "window", "policy")
        if re.search(r"\bshowing=true\b", policy) and re.search(r"\bsecure=true\b", policy):
            raise RuntimeError("Unlock the device to run the fixture on its foreground display.")
        dev.shell("wm", "dismiss-keyguard")
        check(b"Success" in dev.run(["install", str(FIXTURE)], "install_fixture", timeout=60), "Fixture installation failed")
        installed = True
        launch = verified(phone.launch_app(PKG, expect={"element": {"resource_id": PKG + ":id/advance"}}, timeout=10))
        ui = phone.get_ui_hierarchy()
        check(ui["xml"].lstrip().startswith("<") and any(e["resource_id"] == PKG + ":id/advance" for e in ui["elements"]), "Native button missing")
        passed(3, activity=ui["activity"], nodes=len(ui["elements"]), launch_trace=launch["trace_id"])

        stage = 4
        status = PKG + ":id/status"
        start = phone.find_element(resource_id=PKG + ":id/advance", text="Start")
        click = verified(start.click(expect={"element": {"resource_id": status, "text": "Ready"}}))
        check(start.route == ["uiautomator2"] and click["target"]["route"] == start.route, "Native lookup invoked a fallback")
        passed(4, route=start.route, bounds=start.element.bounds, trace=click["trace_id"], observed="Ready")

        stage = 5
        query = phone.find_element(class_name="android.widget.EditText", resource_id=PKG + ":id/query")
        text = "自动化 QA42"
        entered = verified(query.input_text(text))
        phone.find_element(resource_id=PKG + ":id/query", text=text)
        check(dev.shell("settings", "get", "secure", "default_input_method") == original_ime, "Keyboard was not restored")
        appended = verified(phone.input_text(" 123", selector={"resource_id": PKG + ":id/query"}))
        actual_text = phone.find_element(resource_id=PKG + ":id/query").element.text
        check(actual_text == text + " 123", f"Unexpected editor content: {actual_text!r}")
        passed(5, route=query.route, observed=actual_text, unicode_trace=entered["trace_id"],
               ascii_trace=appended["trace_id"], ime_restored=True)

        stage = 6
        if "mInputShown=true" in dev.shell("dumpsys", "input_method"):
            verified(phone.press_key("BACK", expect={"package": PKG}))
        rows_id = PKG + ":id/rows"
        region = phone.find_element(resource_id=rows_id).element.bounds
        x = (region[0] + region[2]) // 2
        h = region[3] - region[1]
        def rows():
            return [e["text"] for e in phone.get_ui_hierarchy()["elements"] if e["visible"] and re.fullmatch(r"Row \d+", e["text"])]
        initial = rows()
        swipe = verified(phone.swipe([x, region[1] + h*4//5], [x, region[1] + h//5], 480, expect={"changed": True}))
        final = rows()
        check(initial and final and initial != final, "Visible rows did not change")
        passed(6, previous_rows=initial, current_rows=final, trace=swipe["trace_id"])

        stage = 7
        tree = phone.get_ui_hierarchy()["elements"]
        check(all("ORBIT" not in (e["text"], e["description"]) for e in tree), "Fixture word was present in accessibility data")
        word = phone.find_element(text="ORBIT")
        check(word.route == ["uiautomator2", "ocr"], str(word.route))
        passed(7, native_nodes=len(tree), native_label_matches=0, route=word.route)
        stage = 8
        merged = phone.find_element(text="ORBIT", resource_id=PKG + ":id/board")
        check(merged.element.source == "uiautomator2+ocr" and merged.element.bounds and word.element.confidence >= 0.70,
              "OCR region could not be grounded")
        passed(8, word=word.as_dict(), partial_native_target=merged.as_dict())

        stage = 9
        requests = [{"request_id": "bind", "action": "connect_device", "serial": serial},
                    {"request_id": "canvas", "action": "tap", "params": {"selector": merged.selector.fields(),
                     "expect": {"element": {"resource_id": status, "text": "Canvas pressed"}}, "capture": True}}]
        agent = subprocess.run([sys.executable, "-m", "phone_automation", "--serve", "--artifacts", str(screenshots)],
                               input="\n".join(map(json.dumps, requests)) + "\n", encoding="utf-8", capture_output=True,
                               timeout=75, check=True)
        replies = [json.loads(line) for line in agent.stdout.splitlines()]
        check([item["request_id"] for item in replies] == ["bind", "canvas"] and all(item["ok"] for item in replies),
              f"Unexpected Agent replies: {[(r.get('request_id'), r.get('error')) for r in replies]}")
        result = verified(replies[1]["result"])
        left, top, right, bottom = result["target"]["bounds"]
        point = [(left + right) // 2, (top + bottom) // 2]
        check(result["steps"] == [{"operation": "tap", "acknowledged": True, "point": point}], "Expected a single ADB tap at the recognized word")
        passed(9, entry_point="JSONL --serve", steps=result["steps"], trace=result["trace_id"], bounds=result["target"]["bounds"])
        stage = 10
        check(result["before"]["fingerprint"] != result["after"]["fingerprint"], "Unchanged page fingerprint")
        def status_text(page):
            return next(e["text"] for e in page["elements"] if e["resource_id"] == status)
        check(status_text(result["before"]) == "Ready" and status_text(result["after"]) == "Canvas pressed", "Unexpected status transition")
        evidence = {}
        for name, path in result["screenshots"].items():
            destination = output.parent / f"{output.stem}-{name}.png"
            shutil.copyfile(path, destination)
            evidence[name] = destination.name
        check(set(evidence) == {"before", "after"}, "Missing screenshots")
        passed(10, trace=result["trace_id"], status=result["status"], success=result["success"],
               before=status_text(result["before"]), after=status_text(result["after"]),
               fingerprints=[result[k]["fingerprint"] for k in ("before", "after")], screenshots=evidence)
        stage = 11
        passed(11, observations=check_checkbox(phone))
        stage = 12
        passed(12, **record_canvas_tap(phone, output.parent))
        stage = 13
        passed(13, **check_formatted_input(phone))
        extras = report["additional_checks"] = {}
        try:
            phone.find_element(hint="a violet triangle in the top-left corner")
        except PhoneError as exc:
            check(exc.code == "VISION_REQUIRED", f"Expected a vision request, received {exc.code}")
            handoff = exc.as_dict()["details"]["vision_request"]
            check(Path(handoff["screenshot"]).is_file(), "Vision request lacks a screenshot")
            extras["vision_handoff"] = {"code": exc.code, "size": handoff["size"], "task": handoff["task"]}
        else:
            raise AssertionError("Unexpected match for the absent visual target")
        verified(phone.launch_app(PKG, ".WebScreen"))
        web = phone.wait_for_element(hint="Show details", timeout=8)
        opened = verified(web.click(expect={"element": {"hint": "Web content opened"}}))
        extras["local_webview"] = {"target_source": web.element.source, "verification": opened["postcondition"], "trace": opened["trace_id"]}
        extras["agent_runtime"] = check_agent_runtime(phone)
        print("PASS agent runtime: window guard, deltas, deduplication, reset and editor", flush=True)
        extras["jsonl_session"] = check_jsonl_cleanup(phone, screenshots)
        print("PASS JSONL: invalid rows, one insert, search and keyboard cleanup", flush=True)
        stop = verified(phone.close_app(PKG))
        report["cleanup"]["close_app"] = stop["evidence"]
    except Exception as exc:  # noqa: BLE001 - record the failed stage before restoring the device
        reason = str(exc).replace(serial, "[device]")
        if report["checks"][stage-1]["status"] == "not_run":
            report["checks"][stage-1].update(status="failed", reason=reason)
        report["problem"] = reason
        print(f"FAILED: {reason}", flush=True)
    finally:
        cleanup = []
        if installed:
            cleanup.append(("fixture_removed", lambda: dev.run(["uninstall", PKG], "remove_fixture")))
        if original_ime and dev:
            def restore_input():
                if dev.shell("settings", "get", "secure", "default_input_method") != original_ime:
                    dev.shell("ime", "set", original_ime)
                if helper_present is False and dev.shell("pm", "list", "packages", IME.split("/")[0]):
                    dev.run(["uninstall", IME.split("/")[0]], "remove_test_ime")
            cleanup.append(("input_method_restored", restore_input))
        if was_asleep:
            cleanup.append(("display_returned_to_sleep", lambda: dev.shell("input", "keyevent", "223")))
        for name, operation in cleanup:
            try:
                operation()
                report["cleanup"][name] = True
            except Exception as exc:  # noqa: BLE001 - continue all independent cleanup steps
                report["cleanup"][name] = str(exc).replace(serial, "[device]")
                report["problem"] = f"Cleanup failed: {name}"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int("problem" in report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--output", type=Path, default=default_artifacts() / "real-device.json")
    args = parser.parse_args()
    raise SystemExit(run(args.serial, args.output))
