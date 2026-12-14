"""Check opt-in spelling-popup recovery and operation replay on the bundled test APK."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from benchmark_device import PKG, check, fixture, foreground

from phone_automation import connect_device

FIELD = {"resource_id": PKG + ":id/query"}
SEQUENCES = (
    ("demo", "中文测试", "case_🧪"),
    ("demo", "中文测试", "case_AB"),
    ("AAAA", "BBBB", "CCCC"),
)


def run(serial, output, rounds):
    check(rounds > 0 and serial.strip(), "Choose one test serial and a positive number of rounds.")
    rows = []
    with TemporaryDirectory() as tmp, connect_device(serial, artifacts=tmp) as phone:
        dev = phone.device
        ime = dev.shell("settings", "get", "secure", "default_input_method")
        with fixture(dev):
            for n in range(rounds):
                for sequence in SEQUENCES:
                    dev.shell("am", "start", "-S", "-W", "-n", PKG + "/.Main")
                    phone.wait_for_element(**FIELD, timeout=8)
                    original = dev.display()
                    for value in sequence[:2]:
                        foreground(dev)
                        initial = phone.set_text(value, selector=FIELD, response="compact")
                        check(initial["success"], "Initial write was not verified.")
                        check(phone.find_element(**FIELD).element.text == value, "Initial readback failed.")
                    foreground(dev)
                    args = {"selector": FIELD, "response": "compact", "recover_editor_popup": True,
                            "operation_id": uuid4().hex}
                    start = perf_counter()
                    result = phone.set_text(sequence[2], **args)
                    elapsed = round(1000 * (perf_counter() - start), 2)
                    row = {"trial": n + 1, "target": sequence[2], "elapsed_ms": elapsed,
                           "status": result["status"], "executed": result["executed"],
                           "error": (result["error"] or {}).get("code"),
                           "steps": [s["operation"] for s in result["steps"]],
                           "dismissed": result.get("editor_window_restored", False)}
                    foreground(dev)
                    row["same_window"] = dev.display() == original
                    if row["same_window"]:
                        field = phone.find_element(**FIELD).element
                        row["native_readback_matches"] = dev.editor_text(field) == sequence[2]
                    if result["success"]:
                        replay = phone.set_text(sequence[2], **args)
                        row["deduplicated"] = replay.get("replayed") and replay["trace_id"] == result["trace_id"]
                    rows.append(row)
                    print(json.dumps(row), flush=True)
        report = {"cases": rows, "fixture_removed": not dev.shell("pm", "list", "packages", PKG),
                  "ime_restored": ime == dev.shell("settings", "get", "secure", "default_input_method")}
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf8")
        check(report["ime_restored"] and report["fixture_removed"], "Incomplete cleanup.")
        check(all(row["status"] == "verified" and row.get("native_readback_matches") and row.get("deduplicated")
                  and row["steps"].count("set_text") == 1 and row["steps"].count("dismiss_editor_popup") <= 1
                  for row in rows), "A sequence did not complete with one confirmed write.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=1)
    run(**vars(parser.parse_args()))
