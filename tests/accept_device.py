"""Run the ten acceptance checks on a selected physical Android device."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from phone_automation import PhoneError, connect_device
from phone_automation.actions import default_artifacts
from phone_automation.adb import IME


PKG = "dev.phoneautomation.fixture"
FIXTURE = Path(__file__).resolve().parent / "fixture" / "fixture.apk"
CASES = ["Connect to physical device", "Read device information", "Read native UI hierarchy",
         "Locate and tap native button", "Locate editor and enter Unicode text", "Swipe scrollable list",
         "Escalate from a stable hierarchy with absent canvas text", "Recognize OCR word and screen coordinates",
         "Dispatch ADB tap at the resolved target", "Verify before/after state and screenshot evidence"]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def verified(result):
    check(result["success"] is True and result["executed"] is True,
          f"{result['action']}: {result['status']}, {result['error']}")
    return result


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
        passed(1, transport="ADB", serial=serial, adb=dev.adb.run(["version"], "adb_version").decode().splitlines()[1])
        stage = 2
        info = phone.get_device_info()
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
        launch = verified(phone.launch_app(PKG))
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
        stop = verified(phone.close_app(PKG))
        report["cleanup"]["close_app"] = stop["evidence"]
    except Exception as exc:
        if report["checks"][stage-1]["status"] == "not_run":
            report["checks"][stage-1].update(status="failed", reason=str(exc))
        report["problem"] = str(exc)
        print(f"FAILED: {exc}", flush=True)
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
            except Exception as exc:
                report["cleanup"][name] = str(exc)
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
