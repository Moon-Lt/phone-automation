from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
import time

from .adb import Device
from .errors import PhoneError, log, trace_id
from .models import Bounds, Element, Page, Screen, Selector, center, clip
from .ocr import OcrEngine
from .uiautomator import UIAutomator
from .vision import VisionProvider, VisionRequest, VisionTarget


@dataclass
class Match:
    element: Element
    page: Page
    route: list[str]
    screen: Screen | None = None


class NeedsVision(PhoneError):
    def __init__(self, request: VisionRequest, artifacts: Path, page: Page, words: list[Element], route: list[str], ocr_error=None):
        super().__init__("VISION_REQUIRED", "No unique target could be grounded in UIAutomator2 and OCR.",
                         route=route, page=page.summary(), ocr=[w.public() for w in words[:60]])
        self.request, self.artifacts = request, artifacts
        if ocr_error:
            self.details["ocr_error"] = ocr_error.as_dict()

    def as_dict(self) -> dict:
        data = super().as_dict()
        data["details"] = {**self.details, "vision_request": self.request.external(self.artifacts)}
        return data


def unique(elements: list[Element]) -> Element | None:
    if len(elements) > 1:
        raise PhoneError("AMBIGUOUS_TARGET", "Multiple visible targets match. Refine the selector.",
                         candidates=[e.public() for e in elements[:20]], total=len(elements))
    return elements[0] if elements else None


def inside(point: tuple[int, int], bounds: Bounds) -> bool:
    x, y = point
    return bounds[0] <= x < bounds[2] and bounds[1] <= y < bounds[3]


class Perception:
    def __init__(self, device: Device, ui: UIAutomator, ocr: OcrEngine, artifacts: Path,
                 vision: VisionProvider | None = None, *, poll: float = 0.20, settle_timeout: float = 1.8):
        self.device, self.ui, self.ocr = device, ui, ocr
        self.artifacts, self.vision = artifacts, vision
        self.poll, self.settle_timeout = poll, settle_timeout
        self._ocr_key = self._ocr_value = None
        self._ocr_lock = Lock()

    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        pixels = screen.image().crop(region).tobytes() if region else screen.png
        key = (sha256(pixels).digest(), region)
        with self._ocr_lock:
            if self._ocr_key != key:
                try:
                    words = self.ocr.recognize(screen, region)
                except PhoneError:
                    raise
                except Exception as exc:
                    raise PhoneError("OCR_UNAVAILABLE", f"OCR adapter failed: {type(exc).__name__}") from exc
                self._ocr_key, self._ocr_value = key, words
            return self._ocr_value

    def find(self, selector: Selector, page: Page | None = None, *, deadline: float | None = None,
             within_bounds: Bounds | None = None) -> Match:
        if page is None and selector.resource_id and not selector.within:
            cached = self.ui.last_page
            if isinstance(cached, Page):
                known = cached.native_matches(selector)
                if len(known) == 1 and self._live_match(selector, known[0], cached):
                    return Match(known[0], cached, ["uiautomator2"])
        page = page or self.ui.read()
        until = time.monotonic() + self.settle_timeout
        if deadline is not None:
            until = min(until, deadline)
        last = None
        previous_region = None
        screen = None
        identities = {k: v for k, v in selector.fields().items() if k not in ("text", "hint", "within")}
        while True:
            visible = [e for e in page.scoped(selector) if e.visible and
                       (not within_bounds or (e.bounds and inside(center(e.bounds), within_bounds)))]
            hit = unique([e for e in visible if e.bounds and selector.matches(e)])
            if hit:
                return Match(hit, page, ["uiautomator2"])
            if selector.resource_id and not (selector.text or selector.hint):
                raise PhoneError("ELEMENT_NOT_FOUND", "The native selector is absent.", retryable=True)
            anchors = [e for e in visible if identities and all(getattr(e, k) == v for k, v in identities.items())
                       and (not selector.text or not e.text or e.text in selector.text)]
            region = anchors[0].bounds if len(anchors) == 1 else None
            if within_bounds:
                if region:
                    region = (max(region[0], within_bounds[0]), max(region[1], within_bounds[1]),
                              min(region[2], within_bounds[2]), min(region[3], within_bounds[3]))
                else:
                    region = within_bounds
            fingerprint = page.fingerprint
            if not page.loading and last == fingerprint:
                screen = None
                break
            if region and (page.loading or last is not None):
                screen = self.device.screen()
                sample = (page.display, region, sha256(screen.image().crop(region).tobytes()).digest())
                if previous_region == sample:
                    break
                previous_region = sample
            if time.monotonic() >= until:
                code = "PAGE_LOADING" if page.loading else "PAGE_UNSTABLE"
                raise PhoneError(code, "The window is loading or changing. Observe again.", retryable=True,
                                 page=page.summary())
            last = fingerprint
            time.sleep(min(self.poll, max(0, until - time.monotonic())))
            page = self.ui.read()

        if selector.within and not anchors:
            raise PhoneError("ELEMENT_NOT_FOUND", "The target is absent in the requested container.", retryable=True)
        screen = screen or self.device.screen()
        if screen.size != page.display.size or self.device.display() != page.display:
            raise PhoneError("PAGE_CHANGED", "Display changed before OCR.", retryable=True)
        route = ["uiautomator2", "ocr_region" if region else "ocr"]
        log.info("trace=%s perception=%s native_nodes=%s", trace_id.get(), route[-1], len(page.elements))
        ocr_error = None
        try:
            words = self.recognize(screen, region) if not identities or anchors else []
        except PhoneError as exc:
            if exc.code != "OCR_UNAVAILABLE":
                raise
            words, ocr_error = [], exc
        label = selector.text or selector.hint
        matches = []
        for word in words:
            if word.text != label or not word.bounds or (within_bounds and not inside(center(word.bounds), within_bounds)):
                continue
            if not identities:
                matches.append(word)
                continue
            for anchor in anchors:
                # An unbounded native node can only be associated by its already known label.
                grounded = inside(center(word.bounds), anchor.bounds) if anchor.bounds else anchor.text == word.text
                if grounded:
                    matches.append(replace(anchor, source="uiautomator2+ocr", text=word.text,
                                           bounds=word.bounds, native_bounds=anchor.bounds, confidence=word.confidence))
        hit = unique(matches)
        if hit:
            return Match(hit, page, route, screen)

        request = VisionRequest(screen, selector.hint or f"Locate {selector.fields()} on the current screen.",
                                selector, tuple(anchors), self.device.serial, page.display)
        if self.vision:
            route.append("vision")
            try:
                target = self.vision.locate(request)
            except Exception as exc:
                raise PhoneError("VISION_UNAVAILABLE", f"Vision provider failed: {type(exc).__name__}",
                                 vision_request=request.external(self.artifacts)) from exc
            if target is not None:
                if not isinstance(target, VisionTarget):
                    raise PhoneError("VISION_INVALID", "Provider must return VisionTarget or None.")
                b = target.bounds
                if (not isinstance(b, (tuple, list)) or len(b) != 4 or any(type(v) is not int for v in b)
                        or clip(tuple(b), screen.size) != tuple(b) or type(target.confidence) not in (int, float)
                        or not 0 <= target.confidence <= 1 or not isinstance(target.description, str) or not target.description.strip()):
                    raise PhoneError("VISION_INVALID", "Provider returned an invalid screen target.")
                if target.confidence >= 0.80 and (not within_bounds or inside(center(b), within_bounds)):
                    anchor = unique([e for e in anchors if e.bounds and inside(center(b), e.bounds)])
                    if anchor or not identities:
                        base = anchor or Element("vision", tuple(b), description=target.description)
                        hit = replace(base, source="vision", bounds=tuple(b), confidence=target.confidence,
                                      native_bounds=anchor.bounds if anchor else None)
                        return Match(hit, page, route, screen)
        raise NeedsVision(request, self.artifacts, page, words, route, ocr_error)

    def _live_match(self, selector, known, page):
        if known.editable or known.password or known.enabled is None:
            return False
        rows = self.ui.candidates(selector)
        if not isinstance(rows, list) or len(rows) != 1 or not known.bounds:
            return False
        row = rows[0]
        rect = row.get("visibleBounds") or {}
        bounds = tuple(rect.get(k) for k in ("left", "top", "right", "bottom"))
        return (bounds == known.bounds and row.get("packageName") == known.package
                and row.get("className") == known.class_name and row.get("enabled") == known.enabled
                and row.get("focused") == known.focused and (row.get("text") or "") == known.text
                and (row.get("contentDescription") or "") == known.description
                and all(row.get(k) == getattr(known, k) for k in ("checked", "selected", "scrollable", "clickable"))
                and self.device.display() == page.display)

    def guard(self, match: Match, selector: Selector) -> Match:
        if (match.screen is None and selector.resource_id and not selector.within
                and self._live_match(selector, match.element, match.page)):
            return match
        current_page = self.ui.read()
        if current_page.display != match.page.display:
            raise PhoneError("PAGE_CHANGED", "The activity or orientation changed after targeting.", retryable=True)
        if match.screen is None:
            current = unique(current_page.native_matches(selector))
            if not current or current.bounds != match.element.bounds or current.enabled is False:
                raise PhoneError("PAGE_CHANGED", "The native target moved, disappeared or became disabled.", retryable=True)
            return Match(current, current_page, match.route)
        else:
            if match.element.native_bounds and not any(e.visible and e.enabled is not False and
                    e.bounds == match.element.native_bounds and e.resource_id == match.element.resource_id and
                    e.class_name == match.element.class_name for e in current_page.elements):
                raise PhoneError("PAGE_CHANGED", "The control containing the visual target changed.", retryable=True)
            current = self.device.screen()
            bounds = match.element.bounds
            if (current.size != match.screen.size or
                    current.image().crop(bounds).tobytes() != match.screen.image().crop(bounds).tobytes()):
                raise PhoneError("PAGE_CHANGED", "The visual target changed before dispatch.", retryable=True)
        return Match(match.element, current_page, match.route, match.screen)
