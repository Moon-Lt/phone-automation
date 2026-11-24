from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .errors import PhoneError
from .frames import record_frame
from .models import Bounds, Display, Element, Screen, Selector


@dataclass(frozen=True)
class VisionRequest:
    screen: Screen
    task: str
    selector: Selector
    candidates: tuple[Element, ...]
    serial: str | None = None
    display: Display | None = None

    def external(self, artifacts: Path) -> dict:
        payload = {"task": self.task, "selector": self.selector.fields(), "size": self.screen.size,
                   "coordinates": "screen pixels, origin top-left, bounds [left,top,right,bottom)",
                   "candidates": [e.public() for e in self.candidates]}
        try:
            if self.display and self.serial:
                frame = record_frame(artifacts, self.screen.png, self.serial, self.display)
                payload.update(screenshot=frame["path"], frame=frame["frame"])
            else:
                payload["screenshot"] = self.screen.save(artifacts)
        except PhoneError as exc:
            payload.update(screenshot=None, artifact_error=exc.as_dict())
        return payload


@dataclass(frozen=True)
class VisionTarget:
    description: str
    bounds: Bounds
    confidence: float


class VisionProvider(Protocol):
    def locate(self, request: VisionRequest) -> VisionTarget | None:
        """Inspect request.screen.png. Return None if the target is uncertain."""
        ...
