from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import time

from .adb import Adb
from .app_query import PackageQuerySession, query_apps
from .contract import NATIVE, PAGE_STATE, PREVIEW, START_RECORDING, STOP_RECORDING, TIMEOUT, UI_HIERARCHY, validate
from .errors import PhoneError
from .frames import active_frame_page, preview_bytes, record_frame
from .models import Selector, share_element_fields
from .ocr import OcrEngine, RapidOcr
from .perception import Match, Perception
from .recording import Recorder
from .runtime import Runtime
from .uiautomator import UIAutomator, redact_password_text
from .vision import VisionProvider


class LocatedElement:
    def __init__(self, phone: Phone, selector: Selector, match: Match):
        self.phone, self.selector, self.element = phone, selector, match.element
        self.route = match.route
        self._display = match.page.display

    def as_dict(self):
        return {**self.element.public(), "route": self.route}

    def click(self, **feedback):
        return self._act("tap", feedback)

    def input_text(self, text: str, **feedback):
        return self._act("input_text", {"text": text, **feedback})

    def set_text(self, text: str, **feedback):
        return self._act("set_text", {"text": text, **feedback})

    def _act(self, action, params):
        # Retain known native identity across re-layout and reject a different activity.
        selector = self.selector.fields()
        if self.element.resource_id:
            if set(selector) == {"hint"}:
                if self.selector.hint == self.element.text:
                    selector["text"] = self.element.text
                elif self.selector.hint == self.element.description:
                    selector["description"] = self.element.description
            selector["resource_id"] = self.element.resource_id
        return self.phone.runtime.execute(action, {**params, "selector": selector}, origin=self._display)


class Phone:
    def __init__(self, perception: Perception):
        self.perception = perception
        self.device = perception.device
        self.runtime = Runtime(perception)
        self._recorder = Recorder(self.device, perception.artifacts)
        self._package_queries = None

    def __enter__(self):
        if self._package_queries is None:
            self._package_queries = PackageQuerySession(self.device)
        return self

    def close(self):
        self._recorder.close()
        if self._package_queries is not None:
            self._package_queries.close()
            self._package_queries = None

    def __exit__(self, *_):
        self.close()

    @property
    def serial(self):
        return self.device.serial

    def get_device_info(self):
        return self.device.info()

    def start_recording(self, *, max_seconds=60):
        validate({"max_seconds": max_seconds}, START_RECORDING)
        return self._recorder.start(max_seconds)

    def stop_recording(self, *, recording_id):
        validate({"recording_id": recording_id}, STOP_RECORDING)
        return self._recorder.stop(recording_id)

    def get_current_app(self):
        display = self.device.display()
        return {"package": display.package, "activity": display.activity}

    def query_apps(self, *, name: str | None = None, package: str | None = None) -> dict:
        return query_apps(self.device, name=name, package=package, session=self._package_queries)

    def get_screen(self, *, preview=True, scale=None, quality=None, strict_page=False):
        options = {k: v for k, v in dict(preview=preview, scale=scale, quality=quality).items() if v is not None}
        validate({**options, "strict_page": strict_page}, PREVIEW)
        scale = scale if scale is not None else (0.5 if preview else 1)
        quality = quality if quality is not None else 80
        display = self.device.display()
        fingerprint = active_frame_page(self.perception, display).fingerprint if strict_page else None
        data = preview_bytes(self.perception, scale, quality) if preview else self.device.screen().png
        if strict_page:
            if active_frame_page(self.perception, display).fingerprint != fingerprint:
                raise PhoneError("PAGE_CHANGED", "The page hierarchy changed during capture.", retryable=True)
        elif self.device.display() != display:
            raise PhoneError("PAGE_CHANGED", "The foreground window changed during capture.", retryable=True)
        return record_frame(self.perception.artifacts, data, self.serial, display,
                            preview=preview, scale=scale, quality=quality, page_fingerprint=fingerprint)

    def get_ui_hierarchy(self, *, redact_passwords=False):
        validate({"redact_passwords": redact_passwords}, UI_HIERARCHY)
        page = self.perception.ui.read()
        xml = redact_password_text(page.xml) if redact_passwords else page.xml
        return {**asdict(page.display), "xml": xml, "elements": [e.public() for e in page.elements]}

    def get_page_state(self, *, window="all", format="full"):
        validate({"window": window, "format": format}, PAGE_STATE)
        ui = self.perception.ui
        page = ui.read_active() if window == "active" else ui.read()
        summary = page.summary()
        return share_element_fields(summary) if format == "shared" else summary

    def read_ocr(self):
        display = self.device.display()
        screen = self.device.screen()
        if screen.size != display.size:
            raise PhoneError("PAGE_CHANGED", "Screen dimensions changed during capture.", retryable=True)
        elements = [e.public() for e in self.perception.recognize(screen)]
        if self.device.display() != display:
            raise PhoneError("PAGE_CHANGED", "The foreground window changed during OCR.", retryable=True)
        frame = record_frame(self.perception.artifacts, screen.png, self.serial, display)
        return {"elements": elements, "screenshot": frame["path"], "size": screen.size, "frame": frame["frame"]}

    def find_element(self, **selector) -> LocatedElement:
        query = Selector(**selector)
        return LocatedElement(self, query, self.perception.find(query))

    def wait_for_element(self, *, timeout=10.0, **selector) -> LocatedElement:
        validate(timeout, TIMEOUT)
        query = Selector(**selector)
        end = time.monotonic() + timeout
        last = None
        if not query.hint and not query.within:
            only_native = not query.text and bool(query.resource_id or query.class_name or query.description)
            found = self.perception.ui.wait_native(query, timeout if only_native else min(0.22, timeout))
            if found is False and only_native:
                raise PhoneError("WAIT_TIMEOUT", "Native target did not appear.", retryable=True)
        while True:
            try:
                return LocatedElement(self, query, self.perception.find(query, deadline=end))
            except PhoneError as exc:
                if exc.code not in {"ELEMENT_NOT_FOUND", "PAGE_LOADING", "PAGE_UNSTABLE", "PAGE_CHANGED", "VISION_REQUIRED"}:
                    raise
                if last is None or exc.code != "PAGE_UNSTABLE":
                    last = exc
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise PhoneError("WAIT_TIMEOUT", "Target did not appear within the wait interval.",
                                retryable=True, last_observation=last.as_dict())
            time.sleep(min(self.perception.poll, remaining))

    def wait_until_gone(self, *, selector, timeout=10.0):
        validate(selector, NATIVE)
        validate(timeout, TIMEOUT)
        query = Selector(**selector)
        end = time.monotonic() + timeout
        while True:
            remaining = max(0, end - time.monotonic())
            result = self.perception.ui.wait_native(query, remaining, gone=True)
            if result is True or (result is not False and self.perception.ui.read().confirms_absence(query)):
                return {"gone": True, "selector": selector}
            if result is False or time.monotonic() >= end:
                raise PhoneError("WAIT_TIMEOUT", "Could not confirm that the native target disappeared.", retryable=True)
            time.sleep(min(self.perception.poll, max(0, end - time.monotonic())))

    def execute_action(self, operation=None, **params) -> dict:
        if operation is None:
            operation = params.pop("action", None)
        return self.runtime.execute(operation, params)

    def tap(self, x=None, y=None, *, selector=None, frame=None, frame_guard=None, **feedback):
        params = {k: v for k, v in dict(x=x, y=y, selector=selector, frame=frame, frame_guard=frame_guard).items() if v is not None}
        return self.execute_action("tap", **params, **feedback)

    def swipe(self, start, end, duration_ms=400, **feedback):
        return self.execute_action("swipe", start=list(start), end=list(end), duration_ms=duration_ms, **feedback)

    def scroll(self, direction, **params):
        return self.execute_action("scroll", direction=direction, **params)

    def scroll_to(self, selector, **params):
        return self.execute_action("scroll_to", selector=selector, **params)

    def open_link(self, uri=None, **params):
        if uri is not None:
            params["uri"] = uri
        return self.execute_action("open_link", **params)

    def editor_action(self, action, **params):
        return self.execute_action("editor_action", action=action, **params)

    def input_text(self, text, **params):
        return self.execute_action("input_text", text=text, **params)

    def set_text(self, text, **params):
        """Fill the entire target field, replacing any previous value."""
        return self.execute_action("set_text", text=text, **params)

    def set_checked(self, selector: dict, checked: bool, **feedback):
        """Ensure one visible native checkable control reaches the requested state."""
        return self.execute_action("set_checked", selector=selector, checked=checked, **feedback)

    def press_key(self, key, **feedback):
        return self.execute_action("press_key", key=key, **feedback)

    def launch_app(self, package, activity=None, **feedback):
        params = {"activity": activity} if activity else {}
        return self.execute_action("launch_app", package=package, **params, **feedback)

    def close_app(self, package, **feedback):
        return self.execute_action("close_app", package=package, **feedback)


def list_devices():
    return Adb().devices()


def default_artifacts():
    if configured := os.environ.get("PHONE_AUTOMATION_ARTIFACTS"):
        return Path(configured).resolve()
    cwd = Path.cwd().resolve()
    for parent in (cwd, *cwd.parents):
        if parent.name == "phone-automation" and (parent / "SKILL.md").is_file():
            return parent.parent / "phone-automation-manual" / "artifacts"
    if (cwd / "phone-automation" / "SKILL.md").is_file():
        return cwd / "phone-automation-manual" / "artifacts"
    return cwd / "artifacts"


def connect_device(serial: str | None = None, *, address: str | None = None,
                   artifacts: str | Path | None = None, ocr: OcrEngine | None = None,
                   vision: VisionProvider | None = None) -> Phone:
    device = Adb().select(serial, address)
    directory = Path(artifacts).resolve() if artifacts else default_artifacts()
    return Phone(Perception(device, UIAutomator(device), ocr if ocr is not None else RapidOcr(), directory, vision))
