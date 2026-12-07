"""Read-only UIAutomator2 adapter. Empty XML and an unavailable RPC are distinct."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .adb import Device
from .errors import PhoneError
from .models import Element, Page, Selector, clip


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
        self._client = None
        self.last_page = None
        self._missing_methods = set()

    def _rpc(self, method, *args, timeout=8, optional=False):
        import uiautomator2 as u2

        signature = (method, len(args))
        if optional and signature in self._missing_methods:
            return NotImplemented
        try:
            if self._client is None:
                self._client = u2.connect(self.device.serial)
            return getattr(self._client.jsonrpc, method)(*args, http_timeout=timeout)
        except Exception as exc:
            message = str(exc).lower()
            unsupported_overload = signature == ("dumpWindowHierarchy", 3) and "-32602" in message
            if optional and ("-32601" in message or "method not found" in message or unsupported_overload):
                self._missing_methods.add(signature)
                return NotImplemented
            self._client = None
            self.last_page = None
            self.device.check_online()  # propagates transport and authorization errors as such
            raise PhoneError("UI_UNAVAILABLE", f"UIAutomator2 {method} failed: {type(exc).__name__}",
                             retryable=True) from exc

    def read(self) -> Page:
        page = self._read_page()
        if (page.elements and page.display.shows_package(page.display.package) and page.display.package
                and not any(e.package == page.display.package for e in page.elements)):
            page = self._read_page()
        self.last_page = page
        return page

    def read_active(self) -> Page:
        # A one-window snapshot cannot establish uniqueness across all windows.
        self.last_page = None
        xml = self._rpc("dumpWindowHierarchy", False, 64, True, optional=True)
        if xml is NotImplemented:
            raise PhoneError("ACTIVE_WINDOW_UNSUPPORTED", "This UIAutomator2 server does not support active-window hierarchies.")
        page = self._page_from_xml(xml)
        if sum(not element.ancestors for element in page.elements) > 1:
            raise PhoneError("ACTIVE_WINDOW_UNSUPPORTED", "The server returned multiple roots for an active-window request.")
        return page

    def _read_page(self):
        return self._page_from_xml(self._rpc("dumpWindowHierarchy", False, 64))

    def _page_from_xml(self, xml):
        if xml == "":
            xml = "<hierarchy/>"
        if not isinstance(xml, str):
            raise PhoneError("UI_INVALID_HIERARCHY", "UIAutomator2 returned a non-XML response.", retryable=True)
        display = self.device.display()
        return Page(display, parse_hierarchy(xml, display.size), xml)

    @staticmethod
    def native_selector(selector: Selector):
        from uiautomator2 import Selector as NativeSelector
        fields = {"resource_id": "resourceId", "text": "text", "class_name": "className",
                  "description": "description"}
        return NativeSelector(**{fields[k]: v for k, v in selector.fields().items() if k in fields})

    def candidates(self, selector):
        if selector.within or not selector.resource_id:
            return None
        rows = self._rpc("objInfoOfAllInstances", self.native_selector(selector), optional=True)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None
        return rows

    def wait_native(self, selector, seconds, *, gone=False):
        if selector.within or selector.hint:
            return None
        result = self._rpc("waitUntilGone" if gone else "waitForExists", self.native_selector(selector),
                           max(0, int(seconds * 1000)), timeout=seconds + 2, optional=True)
        return result if type(result) is bool else None

    def preview(self, scale, quality):
        return self._rpc("takeScreenshot", scale, quality, optional=True)
