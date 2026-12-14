"""Offline checks for visual polling, late overlays and exact frame comparisons."""
import io
import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock

import pytest
from conftest import native, page, screen
from PIL import Image

from phone_automation.errors import PhoneError
from phone_automation.frames import frame_point, record_frame
from phone_automation.models import Element, Screen, Selector
from phone_automation.perception import VisionMissCache
from phone_automation.vision import VisionTarget


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(rig, monkeypatch):
    clock = Clock()
    for module in ("perception", "actions", "verification"):
        monkeypatch.setattr(f"phone_automation.{module}.time", clock)
    rig.sense.poll, rig.sense.settle_timeout = .2, 1.8
    rig.device.connection_epoch = 1
    rig.sense.vision = Mock()
    rig.sense.vision.locate.return_value = None
    return clock


def miss(rig, query, misses):
    with pytest.raises(PhoneError) as exc:
        rig.sense.find(query, misses=misses)
    assert exc.value.code == "VISION_REQUIRED"


@pytest.mark.parametrize("action", ["wait", "verify"])
def test_one_miss_per_static_wait_with_fresh_evidence(rig, clock, action):
    for count in (1, 2):
        if action == "wait":
            with pytest.raises(PhoneError) as exc:
                rig.phone.wait_for_element(hint="star", timeout=4)
            error = exc.value.as_dict()
            assert error["code"] == "WAIT_TIMEOUT"
        else:
            result = rig.phone.tap(3, 3, timeout=4, expect={"element": {"hint": "star"}})
            error = result["error"]
            assert error["code"] == "POSTCONDITION_TIMEOUT"
        details = error["details"]["last_observation"]["details"]
        assert details["vision_request"]["frame"] and details["vision_request"]["task"] == "star"
        assert rig.sense.vision.locate.call_count == count
        assert rig.device.screen.call_count > count
        assert clock.now == pytest.approx(count * 4)
    rig.ocr.recognize.assert_called_once()


@pytest.mark.parametrize("change", [
    "pixels", "epoch", "serial", "user_id", "window_id", "activity_id", "activity",
    "candidate", "overlay", "query", "expiry",
])
def test_consecutive_miss_needs_the_same_scene_and_query(rig, clock, change):
    anchor = native(resource_id="board")
    rig.state.page = page(anchor)
    query = Selector(resource_id="board", text="Wanted")
    misses = VisionMissCache()
    miss(rig, query, misses)
    miss(rig, query, misses)
    assert misses.repeated and rig.sense.vision.locate.call_count == 1
    if change == "pixels":
        rig.device.screen.side_effect = lambda: screen("black")
    elif change == "epoch":
        rig.device.connection_epoch += 1
    elif change == "serial":
        rig.device.serial = "other"
    elif change == "candidate":
        # checkable and foreign windows are deliberately absent from the layout hash.
        rig.state.page = page(replace(anchor, checkable=True))
    elif change == "overlay":
        rig.state.page = page(anchor, replace(native("IME"), package="keyboard"))
    elif change == "query":
        query = replace(query, text="Another")
    elif change == "expiry":
        clock.sleep(4)
    else:
        display = rig.state.page.display
        rig.state.page.display = replace(display, **{change: 10 if change == "user_id" else "new"})
    miss(rig, query, misses)
    assert not misses.repeated and rig.sense.vision.locate.call_count == 2


def test_wait_detects_new_pixels_and_accepts_threshold_target(rig, clock):
    rig.device.screen.side_effect = [screen(), screen(), screen("black")]
    target = VisionTarget("star", (5, 10, 18, 20), .8)
    rig.sense.vision.locate.side_effect = [None, target]
    hit = rig.phone.wait_for_element(hint="star", timeout=2)
    assert hit.element.confidence == .8 and hit.route[-1] == "vision"
    assert rig.device.screen.call_count == 3 and rig.sense.vision.locate.call_count == 2


@pytest.mark.parametrize("first, code", [
    (TimeoutError(), "VISION_UNAVAILABLE"),
    (object(), "VISION_INVALID"),
    (VisionTarget("star", (5, 10, 18, 20), .79), "VISION_REQUIRED"),
    (VisionTarget("star", (75, 80, 90, 95), .99), "VISION_REQUIRED"),
])
def test_errors_uncertainty_and_unbound_targets_are_not_cached(rig, clock, first, code):
    rig.state.page = page(native(resource_id="board"))
    query = Selector(hint="star", within={"resource_id": "board"})
    misses = VisionMissCache()
    rig.sense.vision.locate.side_effect = [first, VisionTarget("star", (5, 10, 18, 20), .9)]
    with pytest.raises(PhoneError) as exc:
        rig.sense.find(query, misses=misses)
    assert exc.value.code == code
    assert rig.sense.find(query, misses=misses).element.source == "vision"
    assert rig.sense.vision.locate.call_count == 2


def test_ocr_failure_and_intervening_native_ambiguity_invalidate_misses(rig, clock):
    misses, query = VisionMissCache(), Selector(text="Go")
    rig.ocr.recognize.side_effect = [RuntimeError("unavailable"), []]
    miss(rig, query, misses)
    miss(rig, query, misses)
    assert rig.sense.vision.locate.call_count == 2
    rig.state.page = page(native("Go"), native("Go"))
    with pytest.raises(PhoneError) as exc:
        rig.sense.find(query, misses=misses)
    assert exc.value.code == "AMBIGUOUS_TARGET"
    rig.state.page = page()
    miss(rig, query, misses)
    assert rig.sense.vision.locate.call_count == 3


@pytest.mark.parametrize("stage", ["settle", "capture", "display", "ocr", "precise", "vision"])
def test_deadline_stops_before_the_next_expensive_stage(rig, clock, stage):
    rig.state.page = page(native(resource_id="board"))
    query = Selector(hint="star", within={"resource_id": "board"})
    rig.ocr.fast_regions = True
    calls = []

    def step(name, value):
        def run(*args):
            calls.append(name)
            if stage == name:
                clock.sleep(1)
            return value
        return run

    rig.ui.read.side_effect = step("settle", rig.state.page)
    rig.device.screen.side_effect = step("capture", screen())
    rig.device.display.side_effect = step("display", rig.state.page.display)
    rig.ocr.recognize.side_effect = step("ocr", [])
    rig.ocr.recognize_precise.side_effect = step("precise", [])
    rig.sense.vision.locate.side_effect = step("vision", VisionTarget("star", (5, 10, 15, 20), .95))
    with pytest.raises(PhoneError) as exc:
        rig.sense.find(query, deadline=1)
    assert exc.value.code == "PAGE_UNSTABLE" and calls[-1] == stage


@pytest.mark.parametrize("source", ["native", "candidate", "ocr", "frame", "strict_frame"])
def test_new_keyboard_between_lookup_and_dispatch_blocks_touch(rig, source):
    button = native("Go", resource_id="go", enabled=True, clickable=True)
    overlay = replace(native("IME"), package="keyboard")
    initial, covered = page(button), page(button, overlay)
    rig.state.page = initial
    if source in {"native", "candidate"}:
        if source == "native":
            rig.ui.last_page = initial
            rig.ui.read.side_effect = lambda: initial if rig.ui.read.call_count == 1 else covered
        else:
            def candidate(_):
                rig.state.page = covered
                return [{"resourceName": "go", "enabled": True, "packageName": "demo", "text": "Go",
                         "clickable": True, "className": "",
                         "visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40}}]
            rig.ui.candidates.side_effect = candidate
        params = {"selector": {"resource_id": "go"}}
    else:
        frame = screen()
        if source == "ocr":
            rig.ocr.recognize.return_value = [Element("ocr", button.bounds, text="star")]
            params = {"selector": {"text": "star"}}
        else:
            rig.ui.read_active.return_value = initial
            saved = rig.phone.get_screen(preview=False, strict_page=source == "strict_frame")
            params = {"x": 20, "y": 20, "frame": saved["frame"]}

        def capture():
            if source != "ocr" or rig.device.screen.call_count > 1:
                rig.state.page = covered
            return frame

        rig.device.screen.side_effect = capture
    result = rig.phone.tap(**params, expect={"package": "demo"})
    assert result["executed"] is False and result["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


def test_keyboard_opened_during_second_scoped_ocr_blocks_dispatch(rig):
    board = native(resource_id="board")
    rig.state.page = page(board)
    word = Element("ocr", (10, 15, 20, 22), text="star")
    fresh = Image.new("RGB", (100, 200), "white")
    fresh.putpixel((60, 30), (0, 0, 0))
    data = io.BytesIO()
    fresh.save(data, "PNG")
    rig.device.screen.side_effect = [screen(), Screen.from_png(data.getvalue()), screen()]

    def recognize(*_):
        if rig.ocr.recognize.call_count == 2:
            rig.state.page = page(board, replace(native("IME"), package="keyboard"))
        return [word]

    rig.ocr.recognize.side_effect = recognize
    result = rig.phone.tap(selector={"text": "star", "within": {"resource_id": "board"}},
                           expect={"package": "demo"})
    assert rig.ocr.recognize.call_count == 2 and result["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("field", ["activity_id", "window_id"])
def test_stored_frame_rejects_recreated_instance_with_same_title_and_pixels(rig, field):
    display = replace(rig.state.page.display, user_id=0, window_id="one", activity_id="two")
    token = record_frame(rig.artifacts, screen().png, rig.device.serial, display)["frame"]
    rig.state.page.display = replace(display, **{field: "new"})
    result = rig.phone.tap(x=20, y=20, frame=token, expect={"package": "demo"})
    assert result["executed"] is False and result["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


def test_equal_legacy_frames_skip_decode_but_still_require_the_same_window(rig, monkeypatch):
    display, image = rig.state.page.display, screen()
    rig.device.screen.side_effect = lambda: image
    frame = record_frame(rig.artifacts, image.png, rig.device.serial, display)
    meta = json.loads((rig.artifacts / f"frame-{frame['frame']}.json").read_bytes())
    for field in ("window_id", "activity_id", "user_id"):
        meta["display"].pop(field)
    raw = json.dumps(meta).encode()
    token = sha256(raw).hexdigest()
    (rig.artifacts / f"frame-{token}.json").write_bytes(raw)
    monkeypatch.setattr(Image, "open", Mock(side_effect=AssertionError("unexpected decode")))
    assert frame_point(rig.sense, token, (10, 10), display) == (10, 10)
    for change in ({"window_id": "new"}, {"activity_id": "new"}, {"user_id": 10}):
        with pytest.raises(PhoneError) as exc:
            frame_point(rig.sense, token, (10, 10), replace(display, **change))
        assert exc.value.code == "PAGE_CHANGED"
    rig.device.screen.assert_called_once()


def test_changed_frame_converts_only_tap_region_and_checks_one_pixel_difference(rig, monkeypatch):
    display = rig.state.page.display
    token = record_frame(rig.artifacts, screen().png, rig.device.serial, display)["frame"]
    converted, convert = [], Image.Image.convert

    def track(image, *args, **kwargs):
        converted.append(image.size)
        return convert(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", track)
    for point in ((99, 199), (20, 20)):
        image = Image.new("RGBA", display.size, "white")
        image.putpixel(point, (254, 255, 255, 255))
        data = io.BytesIO()
        image.save(data, "PNG")
        fresh = Screen.from_png(data.getvalue())
        rig.device.screen.side_effect = lambda current=fresh: current
        if point == (20, 20):
            with pytest.raises(PhoneError) as exc:
                frame_point(rig.sense, token, (20, 20), display)
            assert exc.value.code == "PAGE_CHANGED"
        else:
            assert frame_point(rig.sense, token, (20, 20), display) == (20, 20)
    assert converted == [(25, 25)] * 4
