from __future__ import annotations

import io
import json
import os
from dataclasses import asdict, dataclass, field
from functools import cached_property
from hashlib import sha256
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

    @property
    def native_only(self) -> bool:
        return not (self.text or self.hint)

    def matches(self, element: Element) -> bool:
        # This runs once per node, often several times on the same snapshot.
        if not (self.resource_id or self.text or self.class_name or self.description):
            return self.hint in (element.text, element.description)
        return ((not self.resource_id or self.resource_id == element.resource_id)
                and (not self.class_name or self.class_name == element.class_name)
                and (not self.text or self.text == element.text)
                and (not self.description or self.description == element.description))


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
    user_id: int | None = None
    # Android can recreate a window with the same title, activity and layout.
    # Include its instance tokens in equality but not the portable layout hash.
    window_id: str | None = None
    activity_id: str | None = None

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

    def require_foreground(self) -> None:
        """Reject a background activity, a foreign dialog or a locked/unknown foreground."""
        if not self.display.package or not self.display.shows_package(self.display.package):
            raise PhoneError("PAGE_CHANGED", "The target app does not own the focused window.", retryable=True)

    def owns(self, node: Element) -> bool:
        return self._belongs_to(node, self.display.package)

    def _belongs_to(self, node: Element, owner: str) -> bool:
        # Android occasionally returns visible children below a hidden or
        # embedded foreign branch. Check every ancestor, including the root.
        if node.package and node.package != owner:
            return False
        for index in node.ancestors:
            ancestor = self.elements[index]
            if not ancestor.visible or (ancestor.package and ancestor.package != owner):
                return False
        return True

    @cached_property
    def _flat_adapter(self) -> bool:
        # Only adapters without hierarchy data may use geometry in lieu of
        # parentage. A real XML root can overlap a list in a different window.
        return "<node" not in self.xml and not any(e.ancestors for e in self.elements)

    def in_container(self, node: Element, index: int) -> bool:
        container = self.elements[index]
        if (node is container or not node.visible or not node.bounds or not container.bounds
                or not self.owns(node) or not self.owns(container)):
            return False
        if index not in node.ancestors and not (self._flat_adapter and node.package == container.package):
            return False
        x, y = center(node.bounds)
        left, top, right, bottom = container.bounds
        return left <= x < right and top <= y < bottom

    def owner_path(self, node: Element):
        """Semantic ancestry independent of keyboard layout or node numbering."""
        return tuple((e.package, e.class_name, e.resource_id, e.description, e.text if not e.password else "")
                     for e in (self.elements[index] for index in node.ancestors))

    def guard_point(self, point: tuple[int, int], target: Element | None = None, *,
                    scope: Element | None = None) -> None:
        """Fail closed when another visible window or actionable branch covers a touch."""
        self.require_foreground()
        owner = target or scope
        if owner is not None and not self.owns(owner):
            raise PhoneError("PAGE_CHANGED", "The target belongs to a different window.", retryable=True)
        x, y = point
        owner_index = next((i for i, e in enumerate(self.elements) if e is owner), None) if owner else None
        index = owner_index if target is not None else None
        branch = None
        for i, node in enumerate(self.elements):
            b = node.bounds
            if not (node.visible and b and b[0] <= x < b[2] and b[1] <= y < b[3]):
                continue
            if not self.owns(node):
                raise PhoneError("PAGE_CHANGED", "Another app covers the touch point.", retryable=True)
            if (owner_index is not None and not node.ancestors and i != owner_index
                    and i not in owner.ancestors and not self._flat_adapter):
                raise PhoneError("AMBIGUOUS_TARGET", "Another window covers the selected point.")
            if not (node.clickable or node.editable):
                continue
            # An explicit child may rely on its clickable ancestor, never the
            # converse. A child button can implement a different operation.
            if ((index is not None and i != index and i not in target.ancestors)
                    or (branch is not None and branch not in node.ancestors)):
                raise PhoneError("AMBIGUOUS_TARGET", "Another control overlaps the selected touch point.")
            branch = i

    def scope_indexes(self, within: dict) -> set[int]:
        scope = dict(within)
        label = scope.pop("contains_text", None)
        ancestors = {i for i, e in enumerate(self.elements)
                     if e.visible and self.owns(e) and all(getattr(e, k) == v for k, v in scope.items())}
        if label:
            contains = {index for i, e in enumerate(self.elements)
                        if e.visible and not e.password and e.text == label and self.owns(e)
                        for index in (*e.ancestors, i)}
            ancestors &= contains
        return ancestors

    def scoped(self, selector: Selector) -> list[Element]:
        if not selector.within:
            return [e for e in self.elements if self.owns(e)]
        ancestors = self.scope_indexes(selector.within)
        return [e for e in self.elements if ancestors.intersection(e.ancestors) and self.owns(e)]

    def native_matches(self, selector):
        return [e for e in self.scoped(selector) if e.visible and e.bounds and selector.matches(e)]

    @cached_property
    def has_foreground_tree(self) -> bool:
        package = self.display.focused_package
        return bool(package) and any(e.visible and e.bounds and e.package == package and self._belongs_to(e, package)
                                     for e in self.elements)

    def confirms_absence(self, selector: Selector) -> bool:
        return (self.display.shows_package(self.display.package) and self.has_foreground_tree
                and not self.native_matches(selector))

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
        # The Android user participates in Display equality and frame binding.
        # Keep the v2 layout digest byte-compatible with earlier releases.
        display = asdict(self.display)
        for key in ("user_id", "window_id", "activity_id"):
            display.pop(key)
        data = json.dumps([display, rows], sort_keys=True).encode()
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

    @cached_property
    def _pixels(self) -> Image.Image:
        return self.image()

    def crop(self, bounds: Bounds) -> Image.Image:
        """Decode once per frame for stability sampling, OCR and the final touch check."""
        return self._pixels.crop(bounds)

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
    # A matching name or size alone cannot certify a cached frame. Rebuild
    # damaged entries from the fresh capture without writing through links.
    if not file.is_symlink() and file.is_file() and file.stat().st_size == len(data) and file.read_bytes() == data:
        return file
    temporary = file.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, file)
    finally:
        temporary.unlink(missing_ok=True)
    return file
