"""Read-only UIAutomator2 adapter. Empty XML and an unavailable RPC are distinct."""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET

from .adb import Device, adb_failure
from .errors import PhoneError
from .models import Element, Page, Selector, clip
from .recovery import (
    observation_expired,
    observation_timeout,
    observe,
    remaining_time,
    transport_budget,
    transport_deadline,
)


def redact_password_text(xml: str) -> str:
    root = ET.fromstring(xml)
    masked = False
    for node in root.iter("node"):
        if node.get("password") == "true" and node.get("text"):
            node.set("text", "")
            masked = True
    return ET.tostring(root, encoding="unicode") if masked else xml


def parse_hierarchy(xml: str, size: tuple[int, int]) -> list[Element]:
    try:
        root = ET.fromstring(xml)
        if root.tag != "hierarchy":
            raise ValueError("Expected a hierarchy root")
    except (ValueError, ET.ParseError) as exc:
        raise PhoneError("UI_INVALID_HIERARCHY", "UIAutomator2 returned invalid XML.", retryable=True) from exc
    elements = []
    stack = [(child, ()) for child in reversed(list(root))]
    while stack:
        node, ancestors = stack.pop()
        if node.tag != "node":
            stack.extend((child, ancestors) for child in reversed(list(node)))
            continue
        index = len(elements)
        stack.extend((child, (*ancestors, index)) for child in reversed(list(node)))
        a = node.attrib
        coords = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", a.get("bounds", ""))
        bounds = clip(tuple(map(int, coords.groups())), size) if coords else None
        flags = {k: a[k] == "true" if k in a else None
                 for k in ("clickable", "enabled", "focused", "selected", "scrollable")}
        for k in ("checkable", "checked"):
            flags[k] = {"true": True, "false": False}.get(a.get(k))
        cls = a.get("class", "")
        editable = a.get("editable") == "true" if "editable" in a else cls.endswith("EditText")
        visible = a.get("visible-to-user", a.get("displayed", "true")) != "false" and (bounds is not None or coords is None)
        elements.append(Element("uiautomator2", bounds, text=a.get("text", ""),
                                resource_id=a.get("resource-id", ""), class_name=cls,
                                description=a.get("content-desc", ""), package=a.get("package", ""),
                                visible=visible, editable=editable, password=a.get("password") == "true",
                                ancestors=ancestors, **flags))
    return elements


class UIAutomator:
    def __init__(self, device: Device):
        self.device = device
        self._clear()

    def _clear(self):
        self._epoch = self.device.connection_epoch
        self._client = None
        self._last_page = None
        self._missing_methods = set()

    def reset(self):
        """Recreate the UI client and its service on the next read, on the same device."""
        self.device.reset_transport()
        self._clear()

    @property
    def last_page(self):
        return self._last_page if self._epoch == self.device.connection_epoch else None

    def _rpc(self, method, *args, timeout=8, optional=False):
        import uiautomator2 as u2

        if self._epoch != self.device.connection_epoch:
            self._clear()
        signature = (method, len(args))
        if optional and signature in self._missing_methods:
            return NotImplemented
        timeout = observation_timeout(timeout)
        limit = getattr(getattr(self.device, "adb", None), "timeout", None)
        # A caller-requested native wait can legitimately take longer
        # than the connection timeout. Handshakes still use the short cap.
        if isinstance(limit, (int, float)) and method not in {"waitForExists", "waitUntilGone"}:
            timeout = min(timeout, limit)
        deadline = transport_deadline(timeout)
        try:
            with transport_budget(timeout) as response_timeout:
                if self._client is None:
                    self._client = u2.connect(self.device.transport)
                http_timeout = response_timeout()
                if method in {"waitForExists", "waitUntilGone"}:
                    args = (args[0], min(args[1], int(http_timeout * 1000)))
                if observation_timeout() is not None and isinstance(self._client, u2.Device):
                    # u2's high-level JSON-RPC wrapper restarts the service and
                    # retries on HTTP errors, including a normal wait expiry.
                    # Within a deadline, let observe() own the only recovery.
                    from uiautomator2.core import _jsonrpc_call

                    result = _jsonrpc_call(self.device.transport, self._client._device_server_port,
                                           method, args, http_timeout, False)
                else:
                    result = getattr(self._client.jsonrpc, method)(*args, http_timeout=http_timeout)
                observation_timeout()
                return result
        except PhoneError as exc:
            if exc.code == "OBSERVATION_TIMEOUT":
                raise
            if exc.code == "ADB_TIMEOUT":
                observation_timeout()
            self.reset()
            raise
        except Exception as exc:
            message = str(exc).lower()
            unsupported_overload = signature == ("dumpWindowHierarchy", 3) and "-32602" in message
            if optional and ("-32601" in message or "method not found" in message or unsupported_overload):
                self._missing_methods.add(signature)
                return NotImplemented
            failure = adb_failure(message)
            if (failure.code in {"DEVICE_UNAUTHORIZED", "DEVICE_PERMISSION"}
                    or (failure.code == "DEVICE_DISCONNECTED" and observation_expired())):
                self.reset()
                raise failure from exc
            # The budget watchdog closes only this read's socket. It does
            # not invalidate the transport, cached references or UI service.
            observation_timeout()
            self.reset()
            if isinstance(self.device, Device):
                self.device.check_online(timeout=remaining_time(deadline))
            else:
                self.device.check_online()
            raise PhoneError("UI_UNAVAILABLE", f"UIAutomator2 {method} failed: {type(exc).__name__}",
                             retryable=True) from exc

    def read(self) -> Page:
        return observe(self.device, "hierarchy", self._read)

    def _read(self):
        self._last_page = None
        page = self._read_page()
        if (page.elements and page.display.shows_package(page.display.package) and page.display.package
                and not any(e.package == page.display.package for e in page.elements)):
            page = self._read_page()
        self._last_page = page
        return page

    def read_active(self) -> Page:
        return observe(self.device, "active_hierarchy", self._read_active)

    def _read_active(self):
        # A one-window snapshot cannot establish uniqueness across all windows.
        self._last_page = None
        xml = self._rpc("dumpWindowHierarchy", False, 64, True, optional=True)
        if xml is NotImplemented:
            raise PhoneError("ACTIVE_WINDOW_UNSUPPORTED", "This UIAutomator2 server does not support active-window hierarchies.")
        page = self._page_from_xml(xml)
        if sum(not element.ancestors for element in page.elements) > 1:
            raise PhoneError("ACTIVE_WINDOW_UNSUPPORTED", "The server returned multiple roots for an active-window request.")
        return page

    def _read_page(self):
        return self._page_from_xml(self._rpc("dumpWindowHierarchy", False, 64))

    def read_for_guarded_tap(self, guard):
        # Not a standalone observation. Only the conditional shell operation can
        # confirm this window, so never publish this provisional tree as last_page.
        self._last_page = None
        xml = observe(self.device, "tap_hierarchy", lambda: self._rpc("dumpWindowHierarchy", False, 64))
        return self._page_from_xml(xml, guard.display)

    def _page_from_xml(self, xml, display=None):
        if xml == "":
            xml = "<hierarchy/>"
        if not isinstance(xml, str):
            raise PhoneError("UI_INVALID_HIERARCHY", "UIAutomator2 returned a non-XML response.", retryable=True)
        display = display or self.device.display()
        return Page(display, parse_hierarchy(xml, display.size), xml)

    @staticmethod
    def native_selector(selector: Selector):
        from uiautomator2 import Selector as NativeSelector
        fields = {"resource_id": "resourceId", "text": "text", "class_name": "className",
                  "description": "description"}
        return NativeSelector(**{fields[k]: v for k, v in selector.fields().items() if k in fields})

    def candidates(self, selector):
        if selector.within or selector.hint:
            return None
        native = self.native_selector(selector)
        rows = observe(self.device, "candidates", lambda: self._rpc("objInfoOfAllInstances", native, optional=True))
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None
        return rows

    def wait_native(self, selector, seconds, *, gone=False):
        if selector.within or selector.hint:
            return None
        method = "waitUntilGone" if gone else "waitForExists"
        native = self.native_selector(selector)
        deadline = time.monotonic() + seconds

        def wait():
            remaining = observation_timeout(max(0, deadline - time.monotonic()))
            return self._rpc(method, native, round(remaining * 1000), timeout=remaining + 2, optional=True)

        result = observe(self.device, method, wait)
        return result if type(result) is bool else None

    def preview(self, scale, quality):
        return observe(self.device, "preview", lambda: self._rpc("takeScreenshot", scale, quality, optional=True))
