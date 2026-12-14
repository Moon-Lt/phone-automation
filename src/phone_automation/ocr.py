from __future__ import annotations

from math import ceil, floor
from threading import Lock
from typing import Protocol

from .errors import PhoneError
from .models import Bounds, Element, Screen, clip


class OcrEngine(Protocol):
    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        """Return visible text lines in full-screen pixel coordinates."""
        ...


class RapidOcr:
    def __init__(self, min_confidence: float = 0.70, *, fast_regions: bool = False):
        self.min_confidence = min_confidence
        self.fast_regions = fast_regions
        self._model = None
        self._lock = Lock()

    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        return self._read(screen, region, fast=self.fast_regions and region is not None)

    def recognize_precise(self, screen: Screen, region: Bounds) -> list[Element]:
        """Retry an uncertain region at the normal detector size on the same pixels."""
        return self._read(screen, region, fast=False)

    def _read(self, screen: Screen, region: Bounds | None, *, fast: bool) -> list[Element]:
        try:
            image = screen.crop(region) if region is not None else screen.image()
            with self._lock:
                if self._model is None:
                    from rapidocr_onnxruntime import RapidOCR
                    self._model = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
                if self.fast_regions:
                    # One set of ONNX weights serves both crops and full-screen reads.
                    self._model.text_det.limit_side_len = 384 if fast else 736
                rows, _ = self._model(image)
        except Exception as exc:
            raise PhoneError("OCR_UNAVAILABLE", f"Local OCR failed: {type(exc).__name__}: {exc}") from exc
        dx, dy = region[:2] if region else (0, 0)
        elements = []
        for quad, text, score in rows or []:
            if not text.strip() or float(score) < self.min_confidence:
                continue
            xs, ys = zip(*quad)
            bounds = clip((floor(min(xs)) + dx, floor(min(ys)) + dy,
                           ceil(max(xs)) + dx, ceil(max(ys)) + dy), screen.size)
            if bounds:
                elements.append(Element("ocr", bounds, text=text.strip(), confidence=float(score)))
        return elements
