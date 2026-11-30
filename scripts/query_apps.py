"""Query installed Android apps using Phone Automation's bundled DEX."""
import argparse
import json
import sys

from phone_automation.cli import Session


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog="Without a filter, list launchable apps.")
    parser.add_argument("--serial", help="ADB serial when multiple devices are connected")
    filters = parser.add_mutually_exclusive_group()
    filters.add_argument("--name", help="Exact application or launcher label")
    filters.add_argument("--package", help="Exact package name")
    args = parser.parse_args()
    params = {key: value for key, value in (("name", args.name), ("package", args.package)) if value is not None}
    request = {"action": "query_apps", "params": params}
    if args.serial is not None:
        request["serial"] = args.serial
    reply = Session().handle(json.dumps(request))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(reply, ensure_ascii=False, separators=(",", ":")))
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
