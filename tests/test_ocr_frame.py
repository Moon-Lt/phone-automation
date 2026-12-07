from dataclasses import replace
import json
from pathlib import Path

import pytest

from phone_automation.cli import Session
from phone_automation.errors import PhoneError
from phone_automation.models import Element, center
from conftest import page, screen


def test_read_ocr_returns_tappable_full_size_frame(rig):
    captured = screen()
    hit = Element("ocr", (10, 50, 30, 70), text="ORBIT", confidence=0.98)
    rig.device.screen.side_effect = lambda: captured
    rig.ocr.recognize.return_value = [hit]
    session = Session(rig.artifacts)
    session.current = rig.phone

    reply = session.handle('{"action":"read_ocr"}')
    assert reply["ok"]
    result = reply["result"]
    rig.device.screen.assert_called_once_with()
    rig.ocr.recognize.assert_called_once_with(captured, None)
    assert result["elements"] == [hit.public()]
    assert result["size"] == captured.size
    path = Path(result["screenshot"])
    assert path.read_bytes() == captured.png
    frame = json.loads((rig.artifacts / f"frame-{result['frame']}.json").read_bytes())
    assert frame["image"] == path.name and not frame["preview"]

    x, y = center(result["elements"][0]["bounds"])
    reply = session.handle(json.dumps({"action": "tap", "params": {
        "x": x, "y": y, "frame": result["frame"], "expect": {"package": "demo"},
    }}))
    assert reply["ok"]
    rig.device.tap.assert_called_once_with(20, 60)


@pytest.mark.parametrize("change", ["pixels", "window"])
def test_stale_ocr_frame_refuses_tap(rig, change):
    token = rig.phone.read_ocr()["frame"]
    if change == "pixels":
        rig.device.screen.side_effect = lambda: screen("black")
    else:
        rig.state.page = page(activity="demo.Other")
    result = rig.phone.tap(x=20, y=60, frame=token)
    assert result["error"]["code"] == "PAGE_CHANGED"
    assert result["executed"] is False
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("change", ["window", "size"])
def test_read_ocr_rejects_changed_capture(rig, change):
    display = rig.state.page.display
    if change == "window":
        rig.device.display.side_effect = [display, replace(display, focused_window="NotificationShade")]
    else:
        rig.device.display.side_effect = lambda: replace(display, size=(200, 100))
    with pytest.raises(PhoneError) as exc:
        rig.phone.read_ocr()
    assert exc.value.code == "PAGE_CHANGED"
    assert not list(rig.artifacts.glob("frame-*.json"))
