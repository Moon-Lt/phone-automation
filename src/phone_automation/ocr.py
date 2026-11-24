from __future__ import annotations

from math import ceil, floor
from typing import Protocol

from .errors import PhoneError
from .models import Bounds, Element, Screen, clip


class OcrEngine(Protocol):
    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        """Return visible text lines in full-screen pixel coordinates."""
        ...


class RapidOcr:
    def __init__(self, min_confidence: float = 0.70):
        self.min_confidence = min_confidence
        self._model = None

    def recognize(self, screen: Screen, region: Bounds | None = None) -> list[Element]:
        try:
            if self._model is None:
                from rapidocr_onnxruntime import RapidOCR
                self._model = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
            image = screen.image()
            if region is not None:
                image = image.crop(region)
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
