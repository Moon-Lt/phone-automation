"""Persist portable observations and validate taps expressed in their pixel coordinates."""
import base64
import io
import json
from dataclasses import asdict, replace
from hashlib import sha256

from PIL import Image

from .adb import device_identity
from .errors import PhoneError
from .models import Page, Selector, save_content


def active_frame_page(sense, display):
    page = sense.ui.read_active()
    roots = [e for e in page.elements if not e.ancestors]
    if (page.display != display or not display.package or not display.shows_package(display.package)
            or len(roots) != 1 or not roots[0].visible or not roots[0].bounds or roots[0].package != display.package):
        raise PhoneError("PAGE_CHANGED", "Cannot confirm the active window of the observed application.", retryable=True)
    return page


def preview_bytes(sense, scale, quality):
    encoded = sense.ui.preview(scale, quality)
    if isinstance(encoded, str):
        try:
            return base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise PhoneError("SCREENSHOT_INVALID", "Invalid preview encoding.") from exc
    if encoded is not None and encoded is not NotImplemented:
        raise PhoneError("SCREENSHOT_INVALID", "Invalid preview response.")
    image = sense.device.screen().image()
    image.thumbnail(tuple(max(1, round(v * scale)) for v in image.size))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=quality)
    return output.getvalue()


def record_frame(directory, data, serial, display, *, preview=False, scale=1, quality=80, page_fingerprint=None):
    fmt = "jpeg" if preview else "png"
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format.lower() != fmt:
                raise ValueError("Unexpected screenshot format")
            size = image.size
            image.verify()
    except (OSError, ValueError, SyntaxError) as exc:
        raise PhoneError("SCREENSHOT_INVALID", "Unusable screen frame.") from exc
    expected = tuple(max(1, int(v * scale + 0.5)) for v in display.size)
    if any(abs(a-b) > (1 if preview else 0) for a, b in zip(size, expected)):
        raise PhoneError("PAGE_CHANGED", "Screen dimensions changed during capture.", retryable=True)
    try:
        path = save_content(directory, "preview" if preview else "screen", ".jpg" if preview else ".png", data)
        meta = {"serial": serial, "display": asdict(display), "image": path.name, "size": size,
                "preview": preview, "scale": scale, "quality": quality}
        binding = {"page_fingerprint": page_fingerprint} if page_fingerprint is not None else {}
        meta.update(binding)
        encoded = json.dumps(meta, sort_keys=True, ensure_ascii=True).encode()
        token = save_content(directory, "frame", ".json", encoded).stem.removeprefix("frame-")
        return {"frame": token, "path": str(path), "size": size, "screen_size": display.size, "format": fmt, **binding}
    except OSError as exc:
        raise PhoneError("ARTIFACT_ERROR", f"Cannot store the observed frame: {exc}") from exc


def _covers(element, point):
    b = element.bounds
    return b and b[0] <= point[0] < b[2] and b[1] <= point[1] < b[3]


def _guarded_index(page, indices, point):
    if len(indices) > 1:
        raise PhoneError("AMBIGUOUS_TARGET", "The native frame guard matches multiple visible controls.", total=len(indices))
    if not indices:
        raise PhoneError("PAGE_CHANGED", "The native frame guard no longer matches.", retryable=True)
    index = indices[0]
    node = page.elements[index]
    if node.enabled is not True or not _covers(node, point):
        raise PhoneError("PAGE_CHANGED", "The point is outside the confirmed, enabled control.", retryable=True)
    return index


def _check_native_guard(page, guard, point):
    app = page.display.package
    scope = None
    if within := guard.get("within"):
        indices = page.scope_indexes(within)
        if "contains_text" in within:
            # A title from an embedded foreign view cannot establish this app's card identity.
            same_app_ancestors = {i for j, e in enumerate(page.elements)
                                  if e.visible and not e.password and e.package == app and e.text == within["contains_text"]
                                  for i in (*e.ancestors, j)}
            indices &= same_app_ancestors
        scope = _guarded_index(page, [i for i in indices if page.elements[i].package == app], point)
    fields = {k: v for k, v in guard.items() if k != "within"}
    if fields:
        selector = Selector(**fields)
        candidates = [i for i, e in enumerate(page.elements) if e.visible and e.bounds and e.package == app and page.owns(e)
                      and (scope is None or scope in e.ancestors) and selector.matches(e)]
        target = _guarded_index(page, candidates, point)
        page.guard_point(point, page.elements[target])
    else:
        # A within-only guard deliberately permits a child at these coordinates.
        target = scope
        for i, e in enumerate(page.elements):
            if (i != target and i not in page.elements[target].ancestors and target not in e.ancestors
                    and e.visible and (e.clickable or e.editable) and _covers(e, point)):
                raise PhoneError("AMBIGUOUS_TARGET", "Another control overlaps the guarded frame point.")
    return tuple(page.elements[i].public() for i in (scope, target) if i is not None)


def _active_projection(page, root, point):
    """Rebase all-window indices before computing the v2 active-window fingerprint."""
    roots = [(i, e) for i, e in enumerate(page.elements)
             if not e.ancestors and e.visible and e.package == root.package and _covers(e, point)]
    if len(roots) != 1 or roots[0][1] != root:
        raise PhoneError("PAGE_CHANGED", "Cannot identify the active root in the final hierarchy.", retryable=True)
    index, _ = roots[0]
    if index == 0 and all(i == 0 or e.ancestors for i, e in enumerate(page.elements)):
        return page
    elements, positions = [], {}
    for i, e in enumerate(page.elements):
        if i == index or (e.ancestors and e.ancestors[0] == index):
            positions[i] = len(elements)
            elements.append(replace(e, ancestors=tuple(positions[j] for j in e.ancestors)))
    return Page(page.display, elements, "")


def _confirm_active(page, point, guard, fingerprint):
    if fingerprint is not None and page.fingerprint != fingerprint:
        raise PhoneError("PAGE_CHANGED", "The frame's recorded page hierarchy changed.", retryable=True)
    root = next(e for e in page.elements if not e.ancestors)
    if not _covers(root, point) or any(e.visible and e.package != page.display.package and _covers(e, point)
                                      for e in page.elements):
        raise PhoneError("PAGE_CHANGED", "Cannot attribute the point to the observed application.", retryable=True)
    identity = _check_native_guard(page, guard, point) if guard is not None else None
    return root, identity


def frame_point(sense, token, point, display, *, guard=None):
    directory = sense.artifacts.resolve()
    try:
        raw = (directory / f"frame-{token}.json").read_bytes()
        if sha256(raw).hexdigest() != token:
            raise ValueError("Incomplete frame metadata")
        meta = json.loads(raw)
        path = (directory / meta["image"]).resolve()
        if path.parent != directory:
            raise ValueError("Invalid frame path")
        data = path.read_bytes()
        if sha256(data).hexdigest() != path.stem.split("-")[-1]:
            raise ValueError("Frame image changed")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PhoneError("FRAME_UNAVAILABLE", "Cannot read this frame from the task artifacts.") from exc
    # Earlier frames have no instance tokens. They can match only displays
    # that also lack those tokens, never a newly identified window.
    recorded = {"user_id": None, "window_id": None, "activity_id": None, **meta["display"]}
    if meta["serial"] != device_identity(sense.device) or recorded != {**asdict(display), "size": list(display.size)}:
        raise PhoneError("PAGE_CHANGED", "The frame belongs to another device or window.", retryable=True)
    x, y = point
    w, h = meta["size"]
    if not (0 <= x < w and 0 <= y < h):
        raise PhoneError("OUT_OF_BOUNDS", "Coordinate lies outside the recorded image.")
    current = preview_bytes(sense, meta["scale"], meta["quality"]) if meta["preview"] else sense.device.screen().png
    region = max(0, x-12), max(0, y-12), min(w, x+13), min(h, y+13)
    if data != current:
        try:
            with Image.open(io.BytesIO(data)) as old, Image.open(io.BytesIO(current)) as fresh:
                unchanged = (old.size == fresh.size and
                             old.crop(region).convert("RGB").tobytes() == fresh.crop(region).convert("RGB").tobytes())
        except (OSError, ValueError) as exc:
            raise PhoneError("SCREENSHOT_INVALID", "Cannot compare the current screen.") from exc
        if not unchanged:
            raise PhoneError("PAGE_CHANGED", "The image near the tap or the foreground window changed.", retryable=True)
    screen_point = int(x * display.size[0] / w), int(y * display.size[1] / h)
    guarded = guard is not None or "page_fingerprint" in meta
    if guarded:
        page = active_frame_page(sense, display)
        root, identity = _confirm_active(page, screen_point, guard, meta.get("page_fingerprint"))
    # The active hierarchy proves a native guard, but can omit a keyboard or
    # other window covering this point. Recheck all windows after capture.
    fresh_page = sense.ui.read()
    if fresh_page.display != display:
        raise PhoneError("PAGE_CHANGED", "The foreground window changed.", retryable=True)
    fresh_page.guard_point(screen_point)
    if guarded:
        projected = _active_projection(fresh_page, root, screen_point)
        _, final = _confirm_active(projected, screen_point, guard, meta.get("page_fingerprint"))
        if identity != final:
            raise PhoneError("PAGE_CHANGED", "The guarded control or its container changed.", retryable=True)
    return screen_point
