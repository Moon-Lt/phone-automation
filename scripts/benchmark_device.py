"""Opt-in native tap benchmark on one selected Android device.

Run this same script with PYTHONPATH pointing at the baseline (legacy) and the
candidate (refs). One sample per path is one verified checkbox transition.
Timing includes compact UTF-8 serialization of Python response objects. Setup,
foreground safety checks, the Start warm-up and final counter check are excluded.
"""
import argparse
import json
import math
import re
import shlex
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch

from phone_automation import connect_device

PKG = "dev.phoneautomation.fixture"
APK = Path(__file__).resolve().parents[1] / "tests" / "fixture" / "fixture.apk"
TOGGLE = PKG + ":id/toggle"
START = PKG + ":id/advance"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def foreground(device):
    display = device.display()
    check(display.shows_package(PKG) and display.activity == PKG + ".Main", "Fixture lost foreground focus.")


@contextmanager
def fixture(device):
    user = device.current_user()
    marker = "package:" + PKG
    check(marker not in device.shell("pm", "list", "packages", "-u", PKG).splitlines(),
          "Fixture already exists. Refusing to replace it.")
    asleep = bool(re.search(r"mWakefulness=(Asleep|Dozing)", device.shell("dumpsys", "power")))
    attempted = installed = False
    try:
        if asleep:
            device.key("WAKEUP")
            time.sleep(.5)
        policy = device.shell("dumpsys", "window", "policy")
        if re.search(r"\bshowing=true\b", policy):
            check(not re.search(r"\bsecure=true\b", policy), "An unlocked test device is required.")
            device.shell("wm", "dismiss-keyguard")
        attempted = True
        installed = b"Success" in device.run(["install", "--user", user, str(APK)], "install_fixture", timeout=60)
        check(installed, "Installation failed.")
        device.shell("am", "start", "-W", "--user", user, "-n", PKG + "/.Main")
        foreground(device)
        yield
    finally:
        try:
            if attempted:
                def present():
                    return marker in device.shell("pm", "list", "packages", "--user", user, PKG).splitlines()

                if not installed and present():
                    # An install acknowledgement may be lost after the install succeeded.
                    path = device.shell("pm", "path", "--user", user, PKG)
                    check(path.startswith("package:/") and "\n" not in path, "Cannot identify the fixture APK.")
                    data = device.run(["exec-out", shlex.join(["cat", path[8:]])], "verify_fixture")
                    check(data == APK.read_bytes(), "Unexpected package found. Refusing to remove it.")
                    installed = True
                if installed:
                    removed = device.shell("pm", "uninstall", "--user", user, PKG)
                    check(removed == "Success" and not present(), "Fixture removal failed.")
        finally:
            if asleep:
                device.shell("input", "keyevent", "223")


@contextmanager
def count_calls(phone):
    """Count logical calls. Hierarchy dumps are UI RPCs and display reads use shell."""
    from adbutils import AdbClient

    counts = Counter()
    with ExitStack() as stack:
        def wrap(obj, name, metric):
            original = getattr(obj, name)

            def counted(*args, **kwargs):
                counts[metric] += 1
                if metric == "ui_rpc" and args and args[0] == "dumpWindowHierarchy":
                    counts["dumpWindowHierarchy"] += 1
                return original(*args, **kwargs)

            stack.enter_context(patch.object(obj, name, counted))

        wrap(phone.perception.ui, "_rpc", "ui_rpc")
        wrap(phone.device, "rpc_once", "ui_rpc")
        wrap(phone.device, "shell", "shell")
        wrap(phone.device, "display", "display")
        # Includes client-to-ADB server version queries, not just device RPCs.
        wrap(AdbClient, "make_connection", "adb_server_connections")
        yield counts


def json_bytes(data):
    return len(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def merge(before, after):
    if "elements" in after:
        return after
    check(after["base"] == before["snapshot"], "Delta has the wrong base snapshot.")
    nodes = {e["ref"]: e for e in before["elements"] if e["ref"] not in after["removed"]}
    nodes.update((e["ref"], e) for e in after["changed"])
    return {"snapshot": after["snapshot"], "elements": list(nodes.values())}


def tap(phone, mode, page, target, expect):
    element, = [e for e in page["elements"] if e.get("resource_id") == target]
    if mode == "legacy":
        result = phone.tap(selector={"resource_id": target}, expect=expect)
    else:
        result = phone.tap(ref=element["ref"], snapshot=page["snapshot"], response="delta", expect=expect)
    check(result["status"] == "verified" and result["executed"] is True,
          f"Tap not verified ({(result.get('error') or {}).get('code')}).")
    return merge(page, result["after"]), json_bytes(result)


def summarize(rows):
    result = {}
    for key in rows[0]:
        values = sorted(row[key] for row in rows)
        result[key] = {"p50": round(median(values), 3), "p95": values[math.ceil(.95 * len(values)) - 1]}
    return result


def measure(phone, mode, samples):
    observe = phone.get_page_state if mode == "legacy" else phone.observe
    phone.wait_for_element(resource_id=START, timeout=10)
    foreground(phone.device)
    page = observe()
    check(any(e.get("text") == "Idle" for e in page["elements"]), "Expected a fresh fixture.")
    page, _ = tap(phone, mode, page, START, {"element": {"text": "Ready"}})
    rows = {"fresh": [], "reuse_after": []}
    transitions = 0
    with count_calls(phone) as calls:
        for index in range(samples):
            # Balance check/uncheck across paths as well as alternating their order.
            for path in (reversed(rows) if index % 2 else rows):
                foreground(phone.device)
                calls.clear()
                start = time.perf_counter()
                size = 0
                if path == "fresh":
                    page = observe()
                    size = json_bytes(page)
                desired = transitions % 2 == 0
                expect = {"attributes": {"selector": {"resource_id": TOGGLE}, "values": {"checked": desired}}}
                page, response_bytes = tap(phone, mode, page, TOGGLE, expect)
                elapsed = round((time.perf_counter() - start) * 1000, 3)
                transitions += 1
                rows[path].append({"elapsed_ms": elapsed, "json_bytes": size + response_bytes,
                                   "device_calls": calls["ui_rpc"] + calls["shell"],
                                   **{k: calls[k] for k in ("ui_rpc", "dumpWindowHierarchy", "shell", "display",
                                                             "adb_server_connections")}})
    foreground(phone.device)
    phone.find_element(resource_id=PKG + ":id/toggle_count", text=f"Changes: {transitions}")
    return {"mode": mode, "samples_per_path": samples, "verified_transitions": transitions,
            "summary": {k: summarize(v) for k, v in rows.items()}, "samples": rows}


def run(serial, mode, samples, output):
    check(serial.strip() and samples > 0, "Specify one serial and a positive sample count.")
    output.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256(APK.read_bytes()).hexdigest()
    with TemporaryDirectory() as directory, connect_device(serial, artifacts=directory) as phone:
        check(mode == "legacy" or hasattr(phone, "observe"), "The selected version does not support observe().")
        with fixture(phone.device):
            report = measure(phone, mode, samples)
    report.update(apk_sha256=digest, fixture_removed=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--mode", choices=["legacy", "refs"], required=True)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    run(**vars(parser.parse_args()))
