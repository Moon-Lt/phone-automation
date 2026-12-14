"""Measure native and container-scoped wait misses on the bundled test APK."""
import argparse
import json
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmark_device import PKG, START, check, fixture, foreground

from phone_automation import PhoneError, connect_device


def run(serial, output, samples, timeout):
    check(serial.strip() and samples > 0 and .1 <= timeout <= 120, "Invalid wait benchmark options.")
    rows = []
    with (TemporaryDirectory() as tmp, connect_device(serial, artifacts=tmp) as phone,
          fixture(phone.device)):
        phone.wait_for_element(resource_id=START, timeout=8)
        phone.find_element(resource_id=PKG + ":id/rows")
        for _ in range(samples):
            for mode in ("native", "scoped"):
                foreground(phone.device)
                selector = {"resource_id": PKG + ":id/no_match"}
                if mode == "scoped":
                    selector["within"] = {"resource_id": PKG + ":id/rows"}
                epoch = phone.device.connection_epoch
                start = perf_counter()
                try:
                    phone.wait_for_element(**selector, timeout=timeout)
                except PhoneError as exc:
                    check(exc.code == "WAIT_TIMEOUT", f"Unexpected wait error: {exc.code}")
                else:
                    raise AssertionError("A deliberately absent target was found.")
                rows.append({"mode": mode, "ms": round(1000 * (perf_counter() - start), 2),
                             "epoch_delta": phone.device.connection_epoch - epoch})
                phone.wait_for_element(resource_id=START, timeout=5)
    report = {"version": version("phone-automation"), "timeout_seconds": timeout,
              "measurements": rows, "fixture_removed": True}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps(rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--samples", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=.6)
    parser.add_argument("--output", type=Path, required=True)
    run(**vars(parser.parse_args()))
