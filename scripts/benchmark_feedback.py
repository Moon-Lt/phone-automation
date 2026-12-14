"""Reproduce the cost of a static, unsuccessful visual lookup. No ADB or external model."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from phone_automation import Phone
from phone_automation.cli import Session
from phone_automation.models import Display, Element, Page, Screen
from phone_automation.perception import Perception
from phone_automation.snapshots import Snapshot


def size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())


class Clock:
    def __init__(self):
        self.t = 0.0
        self.calls = Counter()

    def monotonic(self):
        return self.t

    def sleep(self, secs):
        self.t += secs

    def event(self, name, ms, result):
        self.calls[name] += 1
        self.t += ms / 1000
        return result


def measure(tmp):
    img = Screen.from_png(Path("verification/real-device-before.png").read_bytes())
    display = Display("demo", "demo.Main", img.size)
    elements = [
        Element(
            "uiautomator2",
            (5, 5 + i * 40, 200, 39 + i * 40),
            text=f"Item {i}",
            resource_id=f"demo:id/item{i}",
            class_name="android.widget.Switch",
            checked=True,
            checkable=True,
            enabled=True,
            clickable=True,
            package="demo",
        )
        for i in range(50)
    ]
    page = Page(display, elements, "")
    words = [
        Element("ocr", (10, i * 30, 90, i * 30 + 20), text=f"Word {i}", confidence=0.95)
        for i in range(60)
    ]
    c = Clock()
    ui = SimpleNamespace(read=lambda: c.event("read", 130, page), last_page=None)
    dev = SimpleNamespace(
        display=lambda: c.event("display", 40, display),
        screen=lambda: c.event("screen", 100, img),
        tap=lambda x, y: c.event("tap", 10, None),
        serial="offline",
        connection_epoch=1,
    )
    ocr = SimpleNamespace(recognize=lambda *_: c.event("ocr", 5, words))
    vision = SimpleNamespace(locate=lambda request: c.event("vision", 200, None))
    s = Session(persistent=True)
    s.current = Phone(Perception(dev, ui, ocr, tmp, vision))
    initial = s.handle('{"action":"observe"}')["result"]
    c.calls.clear()
    c.t = 0.0
    request = {
        "action": "tap",
        "params": {
            "ref": "e1",
            "snapshot": initial["snapshot"],
            "response": "delta",
            "expect": {"element": {"hint": "unavailable"}},
            "timeout": 4,
        },
    }
    with patch("phone_automation.perception.time", c), patch("phone_automation.verification.time", c):
        reply = s.handle(json.dumps(request))
    assert reply["error"]["code"] == "POSTCONDITION_TIMEOUT"
    data = {
        "simulated_calls_excluding_initial_observe": dict(c.calls),
        "jsonl_bytes_before_newline": size(reply),
        "after_bytes": size(reply["result"]["after"]),
        "error_bytes_per_copy": size(reply["error"]),
        "error_duplicated": reply["error"] == reply["result"]["error"],
    }
    before = Snapshot("a" * 24, 1, page.summary(), None, None)
    new = replace(elements[0], text="New")
    updated = Snapshot("b" * 24, 1, Page(display, [new] + elements[1:], "").summary(), None, None)
    inserted = Snapshot("c" * 24, 1, Page(display, [new] + elements, "").summary(), None, None)
    data.update(
        one_edit_delta=size(updated.compact(before)),
        first_insertion_delta=size(inserted.compact(before)),
        first_insertion_compact=size(inserted.compact()),
    )
    return data


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(measure(Path(tmp)), indent=2))
