from __future__ import annotations

from dataclasses import asdict, dataclass, field
from functools import cached_property
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from uuid import uuid4

from PIL import Image

from .errors import PhoneError


Bounds = tuple[int, int, int, int]


def center(bounds: Bounds) -> tuple[int, int]:
    left, top, right, bottom = bounds
    return (left + right) // 2, (top + bottom) // 2


def clip(bounds: Bounds, size: tuple[int, int]) -> Bounds | None:
    x1, y1, x2, y2 = bounds
    region = max(0, x1), max(0, y1), min(size[0], x2), min(size[1], y2)
    return region if region[0] < region[2] and region[1] < region[3] else None


@dataclass(frozen=True)
class Selector:
    text: str = ""
    resource_id: str = ""
    class_name: str = ""
    description: str = ""
    hint: str = ""
    within: dict | None = None

    def __post_init__(self):
        fields = {k: v for k, v in vars(self).items() if k != "within"}
        if not any(fields.values()) or any(not isinstance(v, str) for v in fields.values()):
            raise PhoneError("INVALID_ARGUMENT", "Provide at least one nonempty selector string.")
        if self.within is not None:
            from .contract import SCOPE, validate
            validate(self.within, SCOPE)

    def fields(self) -> dict:
        return {k: v for k, v in vars(self).items() if v}

    def matches(self, element: Element) -> bool:
        semantic = {k: v for k, v in self.fields().items() if k not in ("hint", "within")}
        if not semantic:
            return self.hint in (element.text, element.description)
        return all(getattr(element, k) == v for k, v in semantic.items())


@dataclass(frozen=True)
class Element:
    source: str
    bounds: Bounds | None
    text: str = ""
    resource_id: str = ""
    class_name: str = ""
    description: str = ""
    package: str = ""
    visible: bool = True
    clickable: bool | None = None
    editable: bool | None = None
    enabled: bool | None = None
    focused: bool | None = None
    checked: bool | None = None
    selected: bool | None = None
    scrollable: bool | None = None
    password: bool = False
    confidence: float | None = None
    native_bounds: Bounds | None = None
    ancestors: tuple[int, ...] = field(default_factory=tuple, repr=False)
    checkable: bool | None = None

    def public(self) -> dict:
        data = vars(self).copy()
        data.pop("ancestors")
        if self.password:
            data["text"] = ""
        return data


@dataclass(frozen=True)
class Display:
    package: str
    activity: str
    size: tuple[int, int]
    focused_window: str | None = None

    def shows_package(self, package: str) -> bool:
        if self.package != package:
            return False
        if self.focused_window is None:
            return True  # this Android build did not report window focus
        if not self.focused_window or self.focused_window in {"NotificationShade", "StatusBar", "Keyguard"}:
            return False
        if "/" in self.focused_window:
            return self.focused_window.split("/", 1)[0] == package
        return True

    @property
    def focused_package(self) -> str | None:
        if self.focused_window and "/" in self.focused_window:
            return self.focused_window.split("/", 1)[0]
        return self.package if self.shows_package(self.package) else None


@dataclass
class Page:
    display: Display
    elements: list[Element]
    xml: str = field(repr=False)

    def scope_indexes(self, within: dict) -> set[int]:
        scope = dict(within)
        label = scope.pop("contains_text", None)
        ancestors = {i for i, e in enumerate(self.elements)
                     if e.visible and all(getattr(e, k) == v for k, v in scope.items())}
        if label:
            contains = {index for i, e in enumerate(self.elements) if e.visible and e.text == label
                        for index in (*e.ancestors, i)}
            ancestors &= contains
        return ancestors

    def scoped(self, selector: Selector) -> list[Element]:
        if not selector.within:
            return self.elements
        ancestors = self.scope_indexes(selector.within)
        return [e for e in self.elements if ancestors.intersection(e.ancestors)]

    def native_matches(self, selector):
        return [e for e in self.scoped(selector) if e.visible and e.bounds and selector.matches(e)]

    @cached_property
    def has_foreground_tree(self) -> bool:
        package = self.display.focused_package
        return bool(package) and any(e.visible and e.bounds and e.package == package for e in self.elements)

    def confirms_absence(self, selector: Selector) -> bool:
        return self.has_foreground_tree and not self.native_matches(selector)

    def changed_from(self, before: Page) -> bool:
        old, new = before.display, self.display
        # Two identified foreground components independently establish a navigation,
        # even when their accessibility trees are temporarily unavailable.
        if (old.package and new.package and old.shows_package(old.package) and new.shows_package(new.package)
                and (old.package != new.package or (old.activity and new.activity and old.activity != new.activity))):
            return True
        return before.has_foreground_tree and self.has_foreground_tree and before.fingerprint != self.fingerprint

    @property
    def loading(self) -> bool:
        return any(e.visible and e.class_name.endswith("ProgressBar") and
                   e.package in ("", self.display.package) for e in self.elements)

    @cached_property
    def fingerprint(self) -> str:
        visible = [i for i, e in enumerate(self.elements) if e.visible]
        owner = self.display.focused_package or self.display.package
        selected = [i for i in visible if self.elements[i].package in ("", owner)] or visible
        positions = {i: position for position, i in enumerate(selected)}
        rows = []
        for i in selected:
            e = self.elements[i]
            parent = next((positions[j] for j in reversed(e.ancestors) if j in positions), None)
            # Keep v2 fingerprints comparable to strict frames saved before checkable was exposed.
            fields = e.public()
            fields.pop("checkable")
            rows.append([parent, fields])
        data = json.dumps([asdict(self.display), rows], sort_keys=True).encode()
        return sha256(data).hexdigest()[:20]

    def summary(self, limit: int = 50) -> dict:
        visible = [e for e in self.elements if e.visible and
                   (e.text or e.description or e.clickable or e.editable or e.scrollable)]
        visible.sort(key=lambda e: e.package != self.display.package)
        return {**asdict(self.display), "fingerprint": self.fingerprint, "fingerprint_version": 2,
                "loading": self.loading, "node_count": len(self.elements),
                "elements": [e.public() for e in visible[:limit]],
                "omitted": max(0, len(visible) - limit)}


def share_element_fields(summary: dict) -> dict:
    """Factor repeated attributes from public (already password-masked) rows."""
    rows = summary["elements"]
    if len(rows) < 2:
        return summary
    fields = ("source", "package", "visible", "clickable", "editable", "enabled", "focused",
              "checked", "checkable", "selected", "scrollable", "password", "confidence", "native_bounds")
    defaults = {k: rows[0][k] for k in fields if all(row[k] == rows[0][k] for row in rows[1:])}
    if not defaults:
        return summary
    elements = [{k: v for k, v in row.items() if k not in defaults} for row in rows]
    return {**summary, "element_defaults": defaults, "elements": elements}


@dataclass
class Screen:
    png: bytes = field(repr=False)
    size: tuple[int, int]
    path: str | None = None

    @classmethod
    def from_png(cls, png: bytes) -> Screen:
        try:
            with Image.open(io.BytesIO(png)) as image:
                if image.format != "PNG":
                    raise ValueError("Expected PNG")
                image.verify()
                return cls(png, image.size)
        except (OSError, ValueError, SyntaxError) as exc:
            raise PhoneError("SCREENSHOT_INVALID", "ADB returned an unreadable screenshot.") from exc

    def image(self) -> Image.Image:
        with Image.open(io.BytesIO(self.png)) as image:
            return image.convert("RGB")

    def save(self, directory: Path) -> str:
        if self.path is None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                file = save_content(directory, "screen", ".png", self.png)
                self.path = str(file)
            except OSError as exc:
                raise PhoneError("ARTIFACT_ERROR", f"Cannot save screenshot: {exc}") from exc
        return self.path


def save_content(directory: Path, prefix: str, suffix: str, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    file = directory.resolve() / f"{prefix}-{sha256(data).hexdigest()}{suffix}"
    if not file.exists():
        temporary = file.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            os.replace(temporary, file)
        finally:
            temporary.unlink(missing_ok=True)
    return file
