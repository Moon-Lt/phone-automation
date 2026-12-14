"""Verified no-op toggle benchmark. No clicks should be dispatched."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmark_device import (
    PKG,
    TOGGLE,
    check,
    count_calls,
    fixture,
    foreground,
    summarize,
)

from phone_automation import connect_device
from phone_automation.contract import MUTATIONS


def run(serial, samples, output):
    check(serial.strip() and samples > 0, "Specify one test serial and a positive sample count.")
    recheck = "recheck" in MUTATIONS["set_checked"]["properties"]
    modes = {"default": []}
    if recheck:
        modes["recheck"] = []
    with (TemporaryDirectory() as directory, connect_device(serial, artifacts=directory) as phone,
          fixture(phone.device)):
        phone.wait_for_element(resource_id=TOGGLE, timeout=8)
        phone.find_element(resource_id=PKG + ":id/toggle_count", text="Changes: 0")
        with count_calls(phone) as calls:
            for i in range(samples):
                for mode in (reversed(modes) if i % 2 else modes):
                    foreground(phone.device)
                    calls.clear()
                    opts = {"recheck": True} if mode == "recheck" else {}
                    start = perf_counter()
                    result = phone.set_checked({"resource_id": TOGGLE}, False, response="compact", **opts)
                    elapsed = round((perf_counter() - start) * 1000, 3)
                    check(result["success"] and result["executed"] is False and not result["steps"],
                          "Expected a verified no-op.")
                    modes[mode].append({"elapsed_ms": elapsed, "xml": calls["dumpWindowHierarchy"],
                                        "device_calls": calls["ui_rpc"] + calls["shell"]})
        phone.find_element(resource_id=PKG + ":id/toggle_count", text="Changes: 0")
    report = {"measurements": modes, "summary": {mode: summarize(rows) for mode, rows in modes.items()},
              "verified_changes": 0, "fixture_removed": True}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    run(**vars(parser.parse_args()))
