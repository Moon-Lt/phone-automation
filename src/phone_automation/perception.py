from __future__ import annotations

from collections import OrderedDict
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


@dataclass(frozen=True)
class ScrollContainer:
    element: Element
    selector: Selector | None

    def index(self, page):
        candidates = page.native_matches(self.selector) if self.selector else [
            e for e in page.elements if e.visible and e.bounds and e.scrollable and e.package == page.display.package]
        current = unique(candidates)
        fields = ("package", "class_name", "resource_id", "bounds")
        if current is None or current.enabled is False or any(
                getattr(current, key) != getattr(self.element, key) for key in fields):
            raise PhoneError("PAGE_CHANGED", "The scroll container changed.", retryable=True)
        return next(i for i, e in enumerate(page.elements) if e is current)


@dataclass
class Match:
    element: Element
    page: Page
    route: list[str]
    screen: Screen | None = None
    container: ScrollContainer | None = None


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


def intersect(a: Bounds, b: Bounds) -> Bounds | None:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


def foreground_bounds(page: Page) -> Bounds | None:
    package = page.display.package
    if not package or not page.display.shows_package(package):
        return None
    # A dump may expose just a progress bar. Its bounds alone cannot establish
    # that the surrounding canvas is stable, so use the display for sparse trees.
    roots = [(i, e.bounds) for i, e in enumerate(page.elements)
             if not e.ancestors and e.visible and e.package == package]
    if len(roots) == 1:
        index, bounds = roots[0]
        if bounds and any(e.ancestors and e.ancestors[0] == index for e in page.elements):
            return bounds
    return (0, 0, *page.display.size)


def candidates_in_container(page, selector, container_index):
    nodes = [e for e in page.scoped(selector) if e.visible]
    if container_index is None:
        return nodes
    container = page.elements[container_index]
    return [e for e in nodes if e is not container and e.bounds and inside(center(e.bounds), container.bounds)
            and (container_index in e.ancestors or (not e.ancestors and e.package == container.package))]


def visual_scopes(page, selector, container_index):
    if not selector.within:
        return []
    scopes = []
    outer = page.elements[container_index] if container_index is not None else None
    for i in sorted(page.scope_indexes(selector.within)):
        e = page.elements[i]
        if not e.bounds:
            continue
        if outer is None or ((i == container_index or i in outer.ancestors or container_index in e.ancestors)
                             and intersect(e.bounds, outer.bounds)):
            scopes.append(e)
    return scopes


class Perception:
    def __init__(self, device: Device, ui: UIAutomator, ocr: OcrEngine, artifacts: Path,
                 vision: VisionProvider | None = None, *, poll: float = 0.20, settle_timeout: float = 1.8):
        self.device, self.ui, self.ocr = device, ui, ocr
        self.artifacts, self.vision = artifacts, vision
        self.poll, self.settle_timeout = poll, settle_timeout
        self._ocr_cache: OrderedDict[tuple, tuple[Element, ...]] = OrderedDict()
        self._ocr_lock = Lock()

    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        pixels = screen.image().crop(region).tobytes() if region else screen.png
        key = (sha256(pixels).digest(), region, screen.size)
        with self._ocr_lock:
            if key in self._ocr_cache:
                self._ocr_cache.move_to_end(key)
                return list(self._ocr_cache[key])
            try:
                words = self.ocr.recognize(screen, region)
            except PhoneError:
                raise
            except Exception as exc:
                raise PhoneError("OCR_UNAVAILABLE", f"OCR adapter failed: {type(exc).__name__}") from exc
            self._ocr_cache[key] = tuple(words)
            if len(self._ocr_cache) > 2:
                self._ocr_cache.popitem(last=False)
            return list(self._ocr_cache[key])

    def find(self, selector: Selector, page: Page | None = None, *, deadline: float | None = None,
             container: ScrollContainer | None = None) -> Match:
        if page is None and selector.resource_id and not selector.within and container is None:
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
            container_index = container.index(page) if container else None
            visible = candidates_in_container(page, selector, container_index)
            hit = unique([e for e in visible if e.bounds and selector.matches(e)])
            if hit:
                return Match(hit, page, ["uiautomator2"], container=container)
            if selector.resource_id and not (selector.text or selector.hint):
                raise PhoneError("ELEMENT_NOT_FOUND", "The native selector is absent.", retryable=True)
            anchors = [e for e in visible if identities and all(getattr(e, k) == v for k, v in identities.items())
                       and (not selector.text or not e.text or e.text in selector.text)]
            scopes = visual_scopes(page, selector, container_index)
            boundary = container.element.bounds if container else None
            if len(scopes) == 1:
                boundary = intersect(boundary, scopes[0].bounds) if boundary else scopes[0].bounds
            region = boundary
            if len(anchors) == 1 and anchors[0].bounds:
                region = intersect(boundary, anchors[0].bounds) if boundary else anchors[0].bounds
            fingerprint = page.fingerprint
            loading = page.loading
            if not loading and last == fingerprint:
                screen = None
                break
            sample_bounds = region
            if not region and loading and last == fingerprint:
                # A determinate progress bar can stay on a fully usable page indefinitely.
                sample_bounds = foreground_bounds(page)
            if sample_bounds and (loading or last is not None):
                screen = self.device.screen()
                if screen.size != page.display.size:
                    raise PhoneError("PAGE_CHANGED", "Display changed while checking visual stability.", retryable=True)
                sample = (page.display, sample_bounds, fingerprint if region is None else None,
                          sha256(screen.image().crop(sample_bounds).tobytes()).digest())
                if previous_region == sample:
                    break
                previous_region = sample
            else:
                previous_region = None
            if time.monotonic() >= until:
                code = "PAGE_LOADING" if page.loading else "PAGE_UNSTABLE"
                raise PhoneError(code, "The window is loading or changing. Observe again.", retryable=True,
                                 page=page.summary())
            last = fingerprint
            time.sleep(min(self.poll, max(0, until - time.monotonic())))
            page = self.ui.read()

        if selector.within:
            if not unique(scopes) or (identities and not anchors) or not region:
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
            if word.text != label or not word.bounds or (region and intersect(word.bounds, region) != word.bounds):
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
            return Match(hit, page, route, screen, container)

        request = VisionRequest(screen, selector.hint or f"Locate {selector.fields()} on the current screen.",
                                selector, tuple(anchors or scopes or ([container.element] if container else [])),
                                self.device.serial, page.display)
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
                if target.confidence >= 0.80 and (not region or intersect(tuple(b), region) == tuple(b)):
                    anchor = unique([e for e in anchors if e.bounds and inside(center(b), e.bounds)])
                    if anchor or not identities:
                        base = anchor or Element("vision", tuple(b), description=target.description)
                        hit = replace(base, source="vision", bounds=tuple(b), confidence=target.confidence,
                                      native_bounds=anchor.bounds if anchor else None)
                        return Match(hit, page, route, screen, container)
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

    def guard(self, match: Match, selector: Selector, *, current_page: Page | None = None,
              current_screen: Screen | None = None) -> Match:
        if (current_page is None and match.screen is None and selector.resource_id and not selector.within and match.container is None
                and self._live_match(selector, match.element, match.page)):
            return match
        current_page = current_page or self.ui.read()
        if current_page.display != match.page.display:
            raise PhoneError("PAGE_CHANGED", "The activity or orientation changed after targeting.", retryable=True)
        container_index = match.container.index(current_page) if match.container else None
        visible = candidates_in_container(current_page, selector, container_index)
        if match.screen is None:
            current = unique([e for e in visible if e.bounds and selector.matches(e)])
            if not current or current.bounds != match.element.bounds or current.enabled is False:
                raise PhoneError("PAGE_CHANGED", "The native target moved, disappeared or became disabled.", retryable=True)
            return Match(current, current_page, match.route, container=match.container)

        bounds = match.element.bounds
        boundary = match.container.element.bounds if match.container else None
        if selector.within:
            scope = unique(visual_scopes(current_page, selector, container_index))
            previous_index = match.container.index(match.page) if match.container else None
            prior = unique(visual_scopes(match.page, selector, previous_index))
            if (not scope or scope.enabled is False or not prior or scope.bounds != prior.bounds
                    or intersect(bounds, scope.bounds) != bounds):
                raise PhoneError("PAGE_CHANGED", "The visual target's container changed.", retryable=True)
            boundary = intersect(scope.bounds, boundary) if boundary else scope.bounds
        if match.element.native_bounds:
            anchor = unique([e for e in visible if e.enabled is not False and e.bounds == match.element.native_bounds
                             and e.resource_id == match.element.resource_id and e.class_name == match.element.class_name
                             and e.description == match.element.description and e.package == match.element.package])
            if not anchor or (selector.text and anchor.text and anchor.text not in selector.text):
                raise PhoneError("PAGE_CHANGED", "The control containing the visual target changed.", retryable=True)
        current = current_screen or self.device.screen()
        old, fresh = match.screen.image(), current.image()
        if old.size != fresh.size or old.crop(bounds).tobytes() != fresh.crop(bounds).tobytes():
            raise PhoneError("PAGE_CHANGED", "The visual target changed before dispatch.", retryable=True)
        # No native identity binds plain OCR text to this point. If other pixels inside its
        # search region changed, confirm that the label is still unique at the same location.
        if boundary and not match.element.native_bounds and old.crop(boundary).tobytes() != fresh.crop(boundary).tobytes():
            same = None
            if match.element.source == "ocr":
                same = unique([word for word in self.recognize(current, boundary)
                               if word.text == match.element.text and word.bounds
                               and intersect(word.bounds, boundary) == word.bounds])
            if same is None or same.bounds != bounds:
                raise PhoneError("PAGE_CHANGED", "The visual target could not be confirmed in its container.", retryable=True)
        if self.device.display() != current_page.display:
            raise PhoneError("PAGE_CHANGED", "Window changed while checking the visual target.", retryable=True)
        return Match(match.element, current_page, match.route, current, match.container)
