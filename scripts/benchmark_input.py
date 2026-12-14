"""Compare repeated verified typing in a single host session on the bundled fixture."""
import argparse
import json
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from benchmark_device import PKG, check, fixture, foreground

from phone_automation import connect_device
from phone_automation.bound_input import COMPONENT, PACKAGE


def run(serial, samples, output):
    check(serial.strip() and samples > 0, "Select a device and a positive sample count.")
    rows = []
    operations = Counter()
    edit = {"resource_id": PKG + ":id/query"}
    with TemporaryDirectory() as directory:
        phone = connect_device(serial, artifacts=directory)
        dev = phone.device
        user = dev.current_user()
        original = dev.shell("settings", "--user", user, "get", "secure", "default_input_method")

        def helper_present():
            return "package:" + PACKAGE in dev.shell("pm", "list", "packages", "-u", PACKAGE).splitlines()

        def restored():
            return (dev.shell("settings", "--user", user, "get", "secure", "default_input_method") == original
                    and COMPONENT not in dev.shell("ime", "list", "-s").splitlines())

        def trace(fn):
            def measured(*args, **kw):
                name = kw.get("operation") or (args[1] if fn == dev_run else "shell")
                operations[name] += 1
                return fn(*args, **kw)
            return measured

        check(not helper_present(), "Choose a clean test device. The input helper already exists.")
        dev_run = dev.run
        with fixture(dev):
            with patch.object(dev, "run", trace(dev_run)), patch.object(dev, "shell", trace(dev.shell)), phone:
                phone.wait_for_element(**edit)
                check(phone.set_text("warmup", selector=edit)["success"], "Warm-up failed.")
                for i in range(samples):
                    value = f"ID{i:03d}"
                    for action in ("set_text", "input_text"):
                        if action == "input_text":
                            check(phone.set_text("", selector=edit)["success"], "Could not clear field.")
                        foreground(dev)
                        start = perf_counter()
                        result = getattr(phone, action)(value, selector=edit, response="compact")
                        elapsed = round((perf_counter() - start) * 1000, 2)
                        foreground(dev)
                        check(result["success"], f"{action} failed: {(result['error'] or {}).get('code')}")
                        check(phone.find_element(**edit).element.text == value, "Field value differs.")
                        check(restored(), "Keyboard was not restored between operations.")
                        rows.append({"trial": i + 1, "action": action, "ms": elapsed})
            check(restored() and not helper_present(), "Session cleanup failed.")
    timings = {name: median(row["ms"] for row in rows if row["action"] == name)
               for name in ("set_text", "input_text")}
    report = {"version": version("phone-automation"), "measurements": rows, "medians_ms": timings,
              "installs": operations["install_bound_ime"], "removals": operations["remove_bound_ime"],
              "preparations": operations["bound_input_prepare"], "commits": operations["bound_input_commit"],
              "keyboard_restored_between_writes": True, "helper_removed_after_close": True, "fixture_removed": True}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "measurements"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    run(**vars(parser.parse_args()))
