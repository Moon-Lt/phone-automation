from __future__ import annotations

import argparse
import json
import logging
import sys
from uuid import uuid4

from .actions import connect_device, list_devices
from .contract import MUTATIONS, schema, validate_request
from .errors import PhoneError, log, trace_id
from .ocr import RapidOcr


class Session:
    def __init__(self, artifacts=None, *, persistent=False, fast_region_ocr=False):
        self.artifacts, self.current, self.serial = artifacts, None, None
        self.persistent = persistent
        self.fast_region_ocr = fast_region_ocr

    def close(self):
        if self.current is not None:
            self.current.close()
            self.current = None

    def handle(self, message: str) -> dict:
        request_id = None
        token = trace_id.set(uuid4().hex)
        try:
            try:
                request = json.loads(message.lstrip("\ufeff"), parse_constant=reject_constant)
            except (ValueError, RecursionError) as exc:
                raise PhoneError("INVALID_JSON", f"Invalid JSON: {exc}") from exc
            if isinstance(request, dict) and isinstance(request.get("request_id"), str):
                request_id = request["request_id"]
            validate_request(request)
            action, params, serial = request["action"], request.get("params", {}), request.get("serial")
            if action in {"start_recording", "stop_recording"} and not self.persistent:
                raise PhoneError("SESSION_REQUIRED", "Use --serve so recording and device actions share a session.")
            if action == "stop_recording" and (self.current is None or (serial and serial != self.current.serial)):
                raise PhoneError("RECORDING_NOT_FOUND", "The recording belongs to a different session or device.")
            if action == "list_devices":
                data = list_devices()
            else:
                if action == "connect_device" or self.current is None or (serial and serial != self.current.serial):
                    if action == "connect_device" or serial is not None:
                        self.serial = serial or params.get("address")
                    self.close()
                    options = {"ocr": RapidOcr(fast_regions=True)} if self.fast_region_ocr else {}
                    self.current = connect_device(self.serial, address=params.get("address"),
                                                  artifacts=self.artifacts, **options)
                    if self.persistent:
                        self.current.__enter__()
                    self.serial = self.current.serial
                if action == "connect_device":
                    data = {"serial": self.current.serial, "state": "device"}
                elif action in MUTATIONS:
                    data = self.current.execute_action(action, **params)
                    return {"request_id": request_id, "trace_id": data["trace_id"], "ok": data["status"] == "verified",
                            "result": data, "error": data["error"]}
                elif action in {"find_element", "wait_for_element"}:
                    options = dict(params["selector"])
                    if "timeout" in params:
                        options["timeout"] = params["timeout"]
                    data = getattr(self.current, action)(**options).as_dict()
                else:
                    data = getattr(self.current, action)(**params)
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": True, "result": data, "error": None}
        except PhoneError as exc:
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": False, "result": None, "error": exc.as_dict()}
        except Exception as exc:
            log.exception("trace=%s unexpected failure", trace_id.get())
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": False, "result": None,
                    "error": PhoneError("INTERNAL_ERROR", f"Unexpected {type(exc).__name__}: {exc}").as_dict()}
        finally:
            trace_id.reset(token)


def reject_constant(value):
    raise ValueError(f"Non-finite number {value} is not JSON")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Android phone automation over UTF-8 JSON on stdin/stdout")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--schema", action="store_true", help="Print JSON Schema for accepted requests")
    mode.add_argument("--serve", action="store_true", help="Process one JSON request per line until EOF")
    parser.add_argument("--artifacts", help="Directory for screenshots, frame metadata and recordings")
    parser.add_argument("--fast-region-ocr", action="store_true",
                        help="Use a 384-pixel detector short side for cropped OCR")
    parser.add_argument("--verbose", action="store_true", help="Log command names and timings to stderr")
    args = parser.parse_args(argv)
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stderr)
    # Keep third-party HTTP payloads and hierarchy contents out of verbose logs.
    for name in ("uiautomator2", "adbutils", "urllib3", "PIL"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.schema:
        print(json.dumps(schema(), ensure_ascii=False, indent=2))
        return 0
    session = Session(args.artifacts, persistent=args.serve, fast_region_ocr=args.fast_region_ocr)
    try:
        if args.serve:
            for line in sys.stdin:
                print(json.dumps(session.handle(line), ensure_ascii=False, separators=(",", ":")), flush=True)
            return 0
        reply = session.handle(sys.stdin.read())
        print(json.dumps(reply, ensure_ascii=False, separators=(",", ":")), flush=True)
        return 0 if reply["ok"] else 1
    finally:
        session.close()
