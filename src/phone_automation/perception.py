from __future__ import annotations

import json
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .adb import Device, device_identity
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
            e for e in page.elements if e.visible and e.bounds and e.scrollable and e.package == page.display.package
            and page.owns(e)]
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


@dataclass(frozen=True)
class _OcrSample:
    words: tuple[Element, ...]
    precise: bool

    def refine(self, words, region):
        # A retry for B must not discard a fast-pass ambiguity for A. Preserve
        # the original boxes, not just the count, for subsequent scoped queries.
        counts = Counter(w.text for w in self.words if intersect(w.bounds, region) == w.bounds)
        ambiguous = {text for text, count in counts.items() if count > 1}
        if ambiguous:
            words = (tuple(w for w in self.words if w.text in ambiguous)
                     + tuple(w for w in words if w.text not in ambiguous))
        return _OcrSample(words, True)


@dataclass(frozen=True)
class _VisionMiss:
    context: tuple
    scene: tuple
    expires: float


@dataclass
class VisionMissCache:
    """One consecutive provider miss, owned by a single wait or verification."""
    previous: _VisionMiss | None = None
    repeated: bool = False

    def take(self) -> _VisionMiss | None:
        # Any intervening native/OCR hit, ambiguity or exception breaks reuse.
        previous = self.previous
        self.previous, self.repeated = None, False
        return previous if previous and time.monotonic() < previous.expires else None


def _check_deadline(deadline):
    # An adapter already in flight may overrun. Do not start another costly
    # stage afterwards. The polling caller retains its last complete observation.
    if deadline is not None and time.monotonic() >= deadline:
        raise PhoneError("PAGE_UNSTABLE", "The target lookup deadline elapsed.", retryable=True)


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


def _valid_box(bounds, size):
    return (isinstance(bounds, (tuple, list)) and len(bounds) == 4
            and all(type(v) is int for v in bounds) and clip(tuple(bounds), size) == tuple(bounds))


def _ocr_words(words, size):
    for word in words:
        if (not isinstance(word, Element) or not word.visible or word.password
                or not _valid_box(word.bounds, size) or not isinstance(word.text, str)
                or (word.confidence is not None and
                    (type(word.confidence) not in (int, float) or not 0 <= word.confidence <= 1))):
            raise PhoneError("OCR_INVALID", "OCR returned an invalid screen target.")
        # External recognizers supply text and geometry, never native identity.
        yield Element("ocr", tuple(word.bounds), text=word.text, confidence=word.confidence)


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
    return [e for e in nodes if page.in_container(e, container_index)]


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


def _visual_area(visible, selector, scopes, container):
    identities = {k: v for k, v in selector.fields().items() if k not in ("text", "hint", "within")}
    anchors = [e for e in visible if identities and all(getattr(e, k) == v for k, v in identities.items())
               and (not selector.text or not e.text or e.text in selector.text)]
    region = container.element.bounds if container else None
    if len(scopes) == 1:
        region = intersect(region, scopes[0].bounds) if region else scopes[0].bounds
    if len(anchors) == 1 and anchors[0].bounds:
        region = intersect(region, anchors[0].bounds) if region else anchors[0].bounds
    return anchors, region


def _ocr_hit(words, label, region, anchors):
    matches = []
    for word in words:
        if word.text != label or (region and intersect(word.bounds, region) != word.bounds):
            continue
        if not anchors:
            matches.append(word)
        for anchor in anchors:
            # An unbounded node can only be associated by its already known label.
            grounded = inside(center(word.bounds), anchor.bounds) if anchor.bounds else anchor.text == word.text
            if grounded:
                matches.append(replace(anchor, source="uiautomator2+ocr", text=word.text,
                                       bounds=word.bounds, native_bounds=anchor.bounds, confidence=word.confidence))
    return unique(matches)


def _same_branches(before, previous, after, current):
    # Absolute indices may shift when unrelated windows come and go.
    if len(previous) != len(current):
        return False
    for old, new in zip(previous, current):
        if len(old.ancestors) != len(new.ancestors) or (old != new and old.public() != new.public()):
            return False
        for i, j in zip(old.ancestors, new.ancestors):
            a, b = before.elements[i], after.elements[j]
            if a != b and a.public() != b.public():
                return False
    return True


def _same_pixels(old, new, region):
    if old.size != new.size:
        return False
    return old.png == new.png or (region is not None and old.crop(region).tobytes() == new.crop(region).tobytes())


class Perception:
    def __init__(self, device: Device, ui: UIAutomator, ocr: OcrEngine, artifacts: Path,
                 vision: VisionProvider | None = None, *, poll: float = 0.20, settle_timeout: float = 1.8):
        self.device, self.ui, self.ocr = device, ui, ocr
        self.artifacts, self.vision = artifacts, vision
        self.poll, self.settle_timeout = poll, settle_timeout
        self._ocr_cache: OrderedDict[tuple, _OcrSample] = OrderedDict()
        self._ocr_lock = Lock()

    def pause(self, attempt: int, deadline: float, *, repeated_miss: bool = False) -> None:
        """Poll quickly on the first two reads, then back off to the configured interval."""
        remaining = deadline - time.monotonic()
        if remaining > 0:
            delay = self.poll * (0.25, 0.5, 1.0)[min(2, max(0, attempt))]
            if repeated_miss:
                delay = max(delay, min(0.6, self.poll * 3))
            time.sleep(min(delay, remaining))

    def recognize(self, screen: Screen, region: Bounds | None = None, *, label: str | None = None,
                  deadline: float | None = None) -> list[Element]:
        _check_deadline(deadline)
        started = time.monotonic()
        pixels = screen.crop(region).tobytes() if region else screen.png
        key = (sha256(pixels).digest(), region, screen.size)
        precise = None
        if region and getattr(self.ocr, "fast_regions", False) is True:
            precise = getattr(self.ocr, "recognize_precise", None)
        with self._ocr_lock:
            sample = self._ocr_cache.get(key)
            cached, retried = sample is not None, False
            try:
                if sample is None:
                    _check_deadline(deadline)
                    words = tuple(_ocr_words(self.ocr.recognize(screen, region), screen.size))
                    sample = _OcrSample(words, not callable(precise))
                if label and not sample.precise and callable(precise):
                    hits = [w for w in sample.words if w.text == label and intersect(w.bounds, region) == w.bounds]
                    # Reuse the same frame and model. Never turn multiple observed
                    # candidates into an apparently unique match by switching resolution.
                    if not hits or (len(hits) == 1 and (hits[0].confidence or 0) < 0.90):
                        _check_deadline(deadline)
                        retried = True
                        words = tuple(_ocr_words(precise(screen, region), screen.size))
                        sample = sample.refine(words, region)
            except PhoneError:
                raise
            except Exception as exc:
                raise PhoneError("OCR_UNAVAILABLE", f"OCR adapter failed: {type(exc).__name__}") from exc
            self._ocr_cache[key] = sample
            self._ocr_cache.move_to_end(key)
            if len(self._ocr_cache) > 2:
                self._ocr_cache.popitem(last=False)
            log.debug("trace=%s ocr_region=%s cache_hit=%s precise_retry=%s elapsed_ms=%.1f",
                      trace_id.get(), region is not None, cached, retried, (time.monotonic() - started) * 1000)
            return list(sample.words)

    def _vision_context(self, page, selector, container):
        # The portable page fingerprint deliberately omits foreign overlays,
        # Android identity and some state fields. Compare the full observation.
        return (id(self.vision), device_identity(self.device), self.device.connection_epoch,
                page.display, tuple(page.elements), json.dumps(selector.fields(), sort_keys=True), container)

    def find(self, selector: Selector, page: Page | None = None, *, deadline: float | None = None,
             container: ScrollContainer | None = None, misses: VisionMissCache | None = None) -> Match:
        previous = misses.take() if misses is not None else None
        # Direct description-only lookup retains its documented vision handoff.
        # Bounded waits, action targeting and verification need native evidence.
        require_native = selector.native_only and (
            selector.resource_id or selector.class_name or page is not None or deadline is not None)
        read_only = page is None
        if page is None and selector.resource_id and not selector.within and container is None:
            _check_deadline(deadline)
            cached = self.ui.last_page
            if isinstance(cached, Page):
                known = cached.native_matches(selector)
                if len(known) == 1 and self._live_match(selector, known[0], cached, deadline):
                    try:
                        cached.guard_point(center(known[0].bounds))
                    except PhoneError as exc:
                        # The target may be unchanged while an IME or popup has
                        # disappeared. Only a fresh tree can resolve the overlap.
                        if exc.code not in {"PAGE_CHANGED", "AMBIGUOUS_TARGET"}:
                            raise
                    else:
                        return Match(known[0], cached, ["uiautomator2"])
        if page is None:
            _check_deadline(deadline)
            page = self.ui.read()
        origin = page.display
        attempt = 0
        until = time.monotonic() + self.settle_timeout
        if deadline is not None:
            until = min(until, deadline)
        # The previous miss can supply the first stability sample only. Always
        # obtain the new pixels and run native/OCR matching before reusing it.
        if previous and previous.context != self._vision_context(page, selector, container):
            previous = None
        last = page.fingerprint if previous and not page.loading else None
        previous_region = None
        screen = None
        identities = selector.resource_id or selector.class_name or selector.description
        while True:
            if page.display != origin:
                raise PhoneError("PAGE_CHANGED", "The window changed during target lookup.", retryable=True)
            page.require_foreground()
            container_index = container.index(page) if container else None
            visible = candidates_in_container(page, selector, container_index)
            hit = unique([e for e in visible if e.bounds and selector.matches(e)])
            if hit:
                # A native condition can describe a parent label above a button.
                # Dispatch checks the exact target branch again in guard().
                page.guard_point(center(hit.bounds), hit if container else None)
                return Match(hit, page, ["uiautomator2"], container=container)
            if require_native:
                raise PhoneError("ELEMENT_NOT_FOUND", "The native selector is absent.", retryable=True)
            scopes = visual_scopes(page, selector, container_index)
            anchors, region = _visual_area(visible, selector, scopes, container)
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
                _check_deadline(deadline)
                screen = self.device.screen()
                if screen.size != page.display.size:
                    raise PhoneError("PAGE_CHANGED", "Display changed while checking visual stability.", retryable=True)
                sample = (page.display, sample_bounds, fingerprint if region is None else None,
                          sha256(screen.crop(sample_bounds).tobytes()).digest())
                if previous_region == sample:
                    break
                previous_region = sample
            else:
                previous_region = None
            self.pause(attempt, until)
            if time.monotonic() >= until:
                code = "PAGE_LOADING" if page.loading else "PAGE_UNSTABLE"
                raise PhoneError(code, "The window is loading or changing. Observe again.", retryable=True,
                                 page=page.summary())
            last = fingerprint
            attempt += 1
            page = self.ui.read()

        if selector.within and (not unique(scopes) or (identities and not anchors) or not region):
            raise PhoneError("ELEMENT_NOT_FOUND", "The target is absent in the requested container.", retryable=True)
        _check_deadline(deadline)
        screen = screen or self.device.screen()
        _check_deadline(deadline)
        if screen.size != page.display.size or self.device.display() != page.display:
            raise PhoneError("PAGE_CHANGED", "Display changed before OCR.", retryable=True)
        route = ["uiautomator2", "ocr_region" if region else "ocr"]
        log.info("trace=%s perception=%s native_nodes=%s", trace_id.get(), route[-1], len(page.elements))
        ocr_error = None
        label = selector.text or selector.hint
        try:
            words = self.recognize(screen, region, label=label, deadline=deadline) if not identities or anchors else []
        except PhoneError as exc:
            if exc.code != "OCR_UNAVAILABLE":
                raise
            words, ocr_error = [], exc

        def visual_match(element):
            match = Match(element, page, route, screen, container)
            _check_deadline(deadline)
            if read_only:
                # An independent lookup has no subsequent dispatch guard.
                return self.guard(match, selector, current_screen=screen, deadline=deadline)
            if self.device.display() != page.display:
                raise PhoneError("PAGE_CHANGED", "The window changed during visual recognition.", retryable=True)
            page.guard_point(center(element.bounds))
            return match

        hit = _ocr_hit(words, label, region, anchors)
        if hit:
            return visual_match(hit)

        request = VisionRequest(screen, selector.hint or f"Locate {selector.fields()} on the current screen.",
                                selector, tuple(anchors or scopes or ([container.element] if container else [])),
                                device_identity(self.device), page.display)
        if self.vision:
            route.append("vision")
            _check_deadline(deadline)
            if misses is not None and ocr_error is None:
                context = self._vision_context(page, selector, container)
                scene = (request.task, request.candidates, region, sha256(screen.png).digest())
                if (previous and previous.context == context and previous.scene == scene
                        and time.monotonic() < previous.expires):
                    misses.previous, misses.repeated = previous, True
                    raise NeedsVision(request, self.artifacts, page, words, route)
            _check_deadline(deadline)
            try:
                target = self.vision.locate(request)
            except Exception as exc:
                raise PhoneError("VISION_UNAVAILABLE", f"Vision provider failed: {type(exc).__name__}",
                                 vision_request=request.external(self.artifacts)) from exc
            # Only an explicit None is reusable. Do not cache malformed, low
            # confidence, ambiguous or out-of-scope replies, or adapter errors.
            if target is None and misses is not None and ocr_error is None:
                misses.previous = _VisionMiss(context, scene, time.monotonic() + 4.0)
            if target is not None:
                if not isinstance(target, VisionTarget):
                    raise PhoneError("VISION_INVALID", "Provider must return VisionTarget or None.")
                b = target.bounds
                if (not _valid_box(b, screen.size) or type(target.confidence) not in (int, float)
                        or not 0 <= target.confidence <= 1 or not isinstance(target.description, str) or not target.description.strip()):
                    raise PhoneError("VISION_INVALID", "Provider returned an invalid screen target.")
                if target.confidence >= 0.80 and (not region or intersect(tuple(b), region) == tuple(b)):
                    anchor = unique([e for e in anchors if e.bounds and inside(center(b), e.bounds)])
                    if anchor or not identities:
                        base = anchor or Element("vision", tuple(b), description=target.description)
                        hit = replace(base, source="vision", bounds=tuple(b), confidence=target.confidence,
                                      native_bounds=anchor.bounds if anchor else None)
                        return visual_match(hit)
        raise NeedsVision(request, self.artifacts, page, words, route, ocr_error)

    def _live_match(self, selector, known, page, deadline=None):
        if (known.editable or known.password or not known.enabled or not known.package
                or not page.display.shows_package(known.package)):
            return False
        epoch = self.device.connection_epoch
        _check_deadline(deadline)
        rows = self.ui.candidates(selector)
        if not isinstance(rows, list) or len(rows) != 1 or not known.bounds:
            return False
        row = rows[0]
        resource = row.get("resourceName") or row.get("resourceId") or ""
        if (resource or not selector.resource_id) and resource != known.resource_id:
            return False
        rect = row.get("visibleBounds")
        if not isinstance(rect, dict):
            return False
        bounds = tuple(rect.get(k) for k in ("left", "top", "right", "bottom"))
        _check_deadline(deadline)
        return (bounds == known.bounds and row.get("packageName") == known.package
                and row.get("className") == known.class_name and row.get("enabled") == known.enabled
                and row.get("focused") == known.focused and (row.get("text") or "") == known.text
                and (row.get("contentDescription") or "") == known.description
                and all(row.get(k) == getattr(known, k) for k in ("checked", "selected", "scrollable", "clickable"))
                and self.device.display() == page.display and epoch == self.device.connection_epoch)

    def guard(self, match: Match, selector: Selector, *, current_page: Page | None = None,
              current_screen: Screen | None = None, deadline: float | None = None) -> Match:
        if match.screen is not None:
            return self._guard_visual(match, selector, current_page, current_screen, deadline)
        # A native query can reject a vanished/ambiguous target early. A positive
        # candidate cannot establish that the touch is clear of a new overlay.
        if (current_page is None and not selector.hint and not selector.within
                and match.container is None and match.element.enabled and not match.element.editable
                and not match.element.password and getattr(self.ui, "last_page", None) is not match.page
                and callable(getattr(self.ui, "candidates", None))):
            _check_deadline(deadline)
            rows = self.ui.candidates(selector)
            if isinstance(rows, list) and len(rows) != 1:
                if rows:
                    raise PhoneError("AMBIGUOUS_TARGET", "Multiple live candidates match.", total=len(rows))
                raise PhoneError("PAGE_CHANGED", "The native target disappeared.", retryable=True)
        if current_page is None:
            _check_deadline(deadline)
            current_page = self.ui.read()
        if current_page.display != match.page.display:
            raise PhoneError("PAGE_CHANGED", "The activity or orientation changed after targeting.", retryable=True)
        current_page.require_foreground()
        container_index = match.container.index(current_page) if match.container else None
        visible = candidates_in_container(current_page, selector, container_index)
        current = unique([e for e in visible if e.bounds and selector.matches(e)])
        identity = ("package", "resource_id", "class_name", "bounds", "text", "description", "checked")
        if (not current or current.enabled is False
                or any(getattr(current, k) != getattr(match.element, k) for k in identity)):
            raise PhoneError("PAGE_CHANGED", "The native target changed, moved or became disabled.", retryable=True)
        current_page.guard_point(center(current.bounds), current)
        return Match(current, current_page, match.route, container=match.container)

    def _guard_visual(self, match, selector, page, screen, deadline):
        old, target, container = match.screen, match.element, match.container
        previous = container.index(match.page) if container else None
        scopes = visual_scopes(match.page, selector, previous)
        nodes = candidates_in_container(match.page, selector, previous)
        anchors, region = _visual_area(nodes, selector, scopes, container)

        # Recheck the original search area, including the full screen for an
        # unscoped OCR hit. The same pixels at the touch point do not prove
        # uniqueness elsewhere. Vision replies are never reused across scenes.
        captured = screen is None
        if captured:
            _check_deadline(deadline)
            screen = self.device.screen()
        if not _same_pixels(old, screen, target.bounds):
            raise PhoneError("PAGE_CHANGED", "The visual target changed before confirmation.", retryable=True)
        if not _same_pixels(old, screen, region):
            if target.source == "vision":
                raise PhoneError("PAGE_CHANGED", "The vision search area changed.", retryable=True)
            words = self.recognize(screen, region, label=target.text, deadline=deadline)
            same = _ocr_hit(words, target.text, region, anchors)
            if not same or same.bounds != target.bounds or same.native_bounds != target.native_bounds:
                raise PhoneError("PAGE_CHANGED", "The visual target could not be confirmed.", retryable=True)
            # A slow retry can outlast this frame. Bound the retry to one and
            # require unchanged pixels before combining it with native evidence.
            _check_deadline(deadline)
            final = self.device.screen()
            # A supplied frame may also support a second visual condition.
            if not _same_pixels(screen, final, region if captured else None):
                raise PhoneError("PAGE_CHANGED", "The search area changed during OCR.", retryable=True)
            screen, captured = final, True

        if page is None or captured:
            _check_deadline(deadline)
            fresh = self.ui.read()
            if page is not None and (page.display != fresh.display or page.elements != fresh.elements):
                raise PhoneError("PAGE_CHANGED", "The verification page changed during capture.", retryable=True)
            page = fresh
        if page.display != match.page.display:
            raise PhoneError("PAGE_CHANGED", "The window changed during visual recognition.", retryable=True)
        index = container.index(page) if container else None
        visible = candidates_in_container(page, selector, index)
        if any(e.bounds and selector.matches(e) for e in visible):
            raise PhoneError("PAGE_CHANGED", "A native match appeared during visual lookup.", retryable=True)
        current_scopes = visual_scopes(page, selector, index)
        current_anchors, current_region = _visual_area(visible, selector, current_scopes, container)
        scope = unique(current_scopes)
        if container and not selector.within:
            scope = page.elements[index]
            scopes, current_scopes = [match.page.elements[previous]], [scope]
        if (current_region != region or (selector.within and not scope) or (scope and scope.enabled is False)
                or not _same_branches(match.page, scopes + anchors, page, current_scopes + current_anchors)):
            raise PhoneError("PAGE_CHANGED", "The visual target's container or native identity changed.", retryable=True)
        anchor = None
        # native_bounds is also None on a real but unbounded OCR anchor.
        if target.source == "uiautomator2+ocr" or target.native_bounds is not None:
            anchor = unique([e for e in current_anchors if e.bounds == target.native_bounds
                             and e.package == target.package and e.resource_id == target.resource_id
                             and e.description == target.description and e.class_name == target.class_name
                             and (e.bounds is not None or e.text == target.text)])
            if not anchor or anchor.enabled is False:
                raise PhoneError("PAGE_CHANGED", "The native anchor is no longer available.", retryable=True)
        page.guard_point(center(target.bounds), anchor, scope=scope)
        return Match(target, page, match.route, screen, container)
