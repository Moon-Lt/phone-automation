from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .actions import connect_device, default_artifacts, list_devices
from .adb import device_identity, device_key
from .contract import (
    MUTATIONS,
    check_json_values,
    compact_schema,
    normalize_integers,
    schema,
    validate_request,
)
from .errors import PhoneError, log, trace_id
from .journal import OperationJournal
from .ocr import RapidOcr


class Session:
    def __init__(self, artifacts=None, *, persistent=False, fast_region_ocr=False):
        self.artifacts, self.current = artifacts, None
        self.persistent = persistent
        self.fast_region_ocr = fast_region_ocr
        self._lock = RLock()
        self._rebind_required = False

    @property
    def serial(self):
        return self.current.serial if self.current is not None else None

    def close(self):
        with self._lock:
            if self.current is not None:
                self._rebind_required = True
                failure = self.current.close()
                if isinstance(failure, PhoneError):
                    raise failure
                self.current = None

    def _bind(self, serial, address):
        # Keep the old phone available for cleanup and explicit receipt lookup.
        # Neither it nor the proposed target can receive an implicit retry.
        self._rebind_required = True
        if serial and address and serial != address:
            raise PhoneError("INVALID_ARGUMENT", "The serial and wireless address select different devices.")
        requested = serial or address
        options = {"ocr": RapidOcr(fast_regions=True)} if self.fast_region_ocr else {}
        candidate = connect_device(requested, address=address, artifacts=self.artifacts, **options)
        try:
            if requested and candidate.serial != requested:
                raise PhoneError("DEVICE_MISMATCH", "Connected device does not match the requested serial.")
            if self.persistent:
                candidate.__enter__()
            self.close()
        except BaseException:
            candidate.close()
            raise
        self.current = candidate
        self._rebind_required = False

    def handle(self, message: str | bytes) -> dict:
        with self._lock:
            return self._handle(message)

    def _handle(self, message: str | bytes) -> dict:
        request = None
        request_id = None
        token = trace_id.set(uuid4().hex)
        try:
            try:
                if isinstance(message, bytes):
                    message = message.decode("utf-8")
                request = json.loads(message.lstrip("\ufeff"), parse_constant=reject_constant,
                                     object_pairs_hook=_unique_object)
                check_json_values(request)
            except (ValueError, RecursionError) as exc:
                raise PhoneError("INVALID_JSON", f"Invalid JSON: {exc}") from exc
            if isinstance(request, dict) and isinstance(request.get("request_id"), str):
                request_id = request["request_id"]
            validate_request(request)
            action, serial = request["action"], request.get("serial")
            params = normalize_integers(request.get("params", {}))
            address = params.get("address")
            if self._rebind_required and action != "list_devices" and not (serial or address):
                raise PhoneError("DEVICE_REBIND_REQUIRED", "Select the device explicitly by serial or wireless address.")
            if action in {"start_recording", "stop_recording"} and not self.persistent:
                raise PhoneError("SESSION_REQUIRED", "Use --serve so recording and device actions share a session.")
            if action == "stop_recording" and (self.current is None or (serial and serial != self.current.serial)):
                raise PhoneError("RECORDING_NOT_FOUND", "The recording belongs to a different session or device.")
            if action == "list_devices":
                data = list_devices()
            elif action == "get_operation" and (serial or self.serial):
                # A receipt must remain available after the Android transport disappears.
                directory = Path(self.artifacts).resolve() if self.artifacts else default_artifacts()
                target = serial or self.serial
                key = device_identity(self.current.device) if target == self.serial else device_key(target)
                data = OperationJournal(directory, key).get(params["operation_id"])
            else:
                if (action == "connect_device" or self.current is None or (serial and serial != self.serial)
                        or (self._rebind_required and action != "stop_recording")):
                    self._bind(serial, address)
                if action == "connect_device":
                    data = {"serial": self.current.serial, "state": "device"}
                elif action in MUTATIONS:
                    data = self.current.execute_action(action, **params)
                    error = data["error"]
                    if error and params.get("response", "compact" if "ref" in params else "full") != "full":
                        # Keep one copy of the diagnostic evidence at the CLI's top-level error.
                        data = {**data, "error": {**error, "details": {}}}
                    return {"request_id": request_id, "trace_id": data["trace_id"], "ok": data["status"] == "verified",
                            "result": data, "error": error}
                elif action in {"find_element", "wait_for_element"}:
                    options = dict(params["selector"])
                    if "timeout" in params:
                        options["timeout"] = params["timeout"]
                    data = getattr(self.current, action)(**options).as_dict()
                else:
                    data = getattr(self.current, action)(**params)
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": True, "result": data, "error": None}
        except PhoneError as exc:
            # Even a rejected connect request may have changed the caller's
            # intended target. Require a fresh selection before implicit use.
            if isinstance(request, dict) and request.get("action") == "connect_device":
                self._rebind_required = True
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": False, "result": None, "error": exc.as_dict()}
        except Exception as exc:  # noqa: BLE001 - one bad request cannot close the JSONL session
            log.exception("trace=%s unexpected failure", trace_id.get())
            return {"request_id": request_id, "trace_id": trace_id.get(), "ok": False, "result": None,
                    "error": PhoneError("INTERNAL_ERROR", f"Unexpected {type(exc).__name__}: {exc}").as_dict()}
        finally:
            trace_id.reset(token)


def reject_constant(value):
    raise ValueError(f"Non-finite number {value} is not JSON")


def _unique_object(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate object key.")
        fields[key] = value
    return fields


def _wire_char(match):
    # JSON strings may contain Unicode line separators that splitlines() treats as row boundaries.
    code = ord(match[0])
    return "\ufffd" if code >= 0xd800 else f"\\u{code:04x}"


def _emit(reply):
    try:
        line = json.dumps(reply, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, OverflowError, RecursionError):
        # A plugin can supply an invalid diagnostic after Android has acknowledged a write.
        # Preserve the dispatch receipt without trying to run the request again.
        data = reply["result"]
        receipt = None
        if isinstance(data, dict) and "executed" in data:
            keys = ("trace_id", "action", "status", "success", "executed", "operation_id", "operation_state", "replayed")
            receipt = {k: data[k] for k in keys if k in data and isinstance(data[k], (str, bool, type(None)))}
        error = PhoneError("RESPONSE_SERIALIZATION_FAILED",
                           "Could not encode the response. Check the action outcome before retrying.")
        trace = reply["trace_id"]
        reply = {"request_id": reply["request_id"], "trace_id": trace if isinstance(trace, str) else None, "ok": False,
                 "result": receipt, "error": error.as_dict()}
        line = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
    # Device text can contain unpaired UTF-16 units. Keep the UTF-8 response readable.
    print(re.sub(r"[\u0085\u2028\u2029\ud800-\udfff]", _wire_char, line), flush=True)
    return reply["ok"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Android phone automation over UTF-8 JSON on stdin/stdout")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--schema", action="store_true", help="Print JSON Schema for accepted requests")
    mode.add_argument("--schema-compact", action="store_true",
                      help="Print the equivalent compact JSON Schema with local $defs references")
    mode.add_argument("--serve", action="store_true", help="Process one JSON request per line until EOF")
    parser.add_argument("--artifacts", help="Directory for screenshots, frame metadata and recordings")
    parser.add_argument("--fast-region-ocr", action="store_true",
                        help="Use a 384-pixel detector short side for cropped OCR")
    parser.add_argument("--verbose", action="store_true", help="Log command names and timings to stderr")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stderr)
    # Keep third-party HTTP payloads and hierarchy contents out of verbose logs.
    for name in ("uiautomator2", "adbutils", "urllib3", "PIL"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if args.schema:
        print(json.dumps(schema(), ensure_ascii=False, indent=2))
        return 0
    if args.schema_compact:
        print(json.dumps(compact_schema(), ensure_ascii=False, separators=(",", ":")))
        return 0
    session = Session(args.artifacts, persistent=args.serve, fast_region_ocr=args.fast_region_ocr)
    # Decode only one request at a time. A text wrapper may buffer and decode bytes from later lines.
    source = getattr(sys.stdin, "buffer", sys.stdin)
    status = 0
    try:
        if args.serve:
            for line in source:
                _emit(session.handle(line))
        elif not _emit(session.handle(source.read())):
            status = 1
    finally:
        try:
            session.close()
        except PhoneError as exc:
            log.error("Session cleanup failed: %s", exc.code)
            status = 1
    return status
