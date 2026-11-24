"""Persist portable observations and validate taps expressed in their pixel coordinates."""
import base64
from dataclasses import asdict
from hashlib import sha256
import io
import json

from PIL import Image

from .errors import PhoneError
from .models import save_content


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


def record_frame(directory, data, serial, display, *, preview=False, scale=1, quality=80):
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
        encoded = json.dumps(meta, sort_keys=True, ensure_ascii=True).encode()
        token = save_content(directory, "frame", ".json", encoded).stem.removeprefix("frame-")
        return {"frame": token, "path": str(path), "size": size, "screen_size": display.size, "format": fmt}
    except OSError as exc:
        raise PhoneError("ARTIFACT_ERROR", f"Cannot store the observed frame: {exc}") from exc


def frame_point(sense, token, point, display):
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
    if meta["serial"] != sense.device.serial or meta["display"] != {**asdict(display), "size": list(display.size)}:
        raise PhoneError("PAGE_CHANGED", "The frame belongs to another device or window.", retryable=True)
    x, y = point
    w, h = meta["size"]
    if not (0 <= x < w and 0 <= y < h):
        raise PhoneError("OUT_OF_BOUNDS", "Coordinate lies outside the recorded image.")
    current = preview_bytes(sense, meta["scale"], meta["quality"]) if meta["preview"] else sense.device.screen().png
    region = max(0, x-12), max(0, y-12), min(w, x+13), min(h, y+13)
    try:
        with Image.open(io.BytesIO(data)) as old, Image.open(io.BytesIO(current)) as fresh:
            unchanged = old.size == fresh.size and old.convert("RGB").crop(region).tobytes() == fresh.convert("RGB").crop(region).tobytes()
    except (OSError, ValueError) as exc:
        raise PhoneError("SCREENSHOT_INVALID", "Cannot compare the current screen.") from exc
    if not unchanged or sense.device.display() != display:
        raise PhoneError("PAGE_CHANGED", "The image near the tap or the foreground window changed.", retryable=True)
    return int(x * display.size[0] / w), int(y * display.size[1] / h)
