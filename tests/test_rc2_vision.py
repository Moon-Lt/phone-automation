"""Regression cases found by the RC2 review. All devices and effects are simulated."""

import io
from unittest.mock import Mock

import pytest
from conftest import native, page, screen
from PIL import Image

from phone_automation.errors import PhoneError
from phone_automation.models import Element, Screen
from phone_automation.vision import VisionTarget

OK = {"package": "demo"}
BOX = (10, 15, 20, 23)


def word(label="Go", bounds=BOX):
    return Element("ocr", bounds, text=label, confidence=0.98)


def assert_stopped(rig, result):
    assert not rig.device.tap.called, (rig.device.tap.call_args, result["status"], result["error"])
    assert result["executed"] is False
    assert result["error"]["code"] in {"PAGE_CHANGED", "AMBIGUOUS_TARGET", "ELEMENT_NOT_FOUND"}


@pytest.mark.parametrize("strict", [False, True])
def test_final_full_hierarchy_invalidates_earlier_active_frame(rig, strict):
    # Same activity, same pixels at the button, but the final hierarchy
    # already reports that card A has been replaced by card B.
    def card(label):
        return page(
            native(label, enabled=True, resource_id="card"),
            native("Go", bounds=BOX, enabled=True, resource_id="go", ancestors=(0,), clickable=True),
        )

    first, second = card("A"), card("B")
    rig.state.page = first
    rig.ui.read_active.side_effect = lambda: rig.state.page
    saved = rig.phone.get_screen(preview=False, strict_page=strict)

    def read_active():
        rig.state.page = second
        return first

    rig.ui.read_active.side_effect = read_active
    guard = (
        {}
        if strict
        else {"frame_guard": {"resource_id": "go", "within": {"resource_id": "card", "contains_text": "A"}}}
    )
    result = rig.phone.tap(x=15, y=19, frame=saved["frame"], expect=OK, **guard)
    assert rig.state.page is second
    assert_stopped(rig, result)


@pytest.mark.parametrize("provider", ["ocr", "vision"])
def test_compound_expectation_cannot_join_mutually_exclusive_states(rig, provider):
    # The original page has no dialog and no visual label. The new page
    # already contains the dialog when its visual label becomes available.
    rig.state.page = page(native("Ready"))
    second = page(native("Dialog", resource_id="dialog"))

    def capture():
        rig.state.page = second
        return screen()

    rig.device.screen.side_effect = capture
    if provider == "ocr":
        rig.ocr.recognize.return_value = [word("Done")]
    else:
        rig.sense.vision = Mock()
        rig.sense.vision.locate.return_value = VisionTarget("Done", BOX, 0.97)
    result = rig.phone.tap(
        1, 1, timeout=0.1, expect={"gone": {"resource_id": "dialog"}, "element": {"text": "Done"}}
    )
    rig.device.tap.assert_called_once()
    assert rig.state.page is second
    assert not result["success"], (
        result["status"],
        result["after"]["elements"][0]["text"],
        second.elements[0].text,
    )


def test_unbounded_native_identity_must_survive_visual_guard(rig):
    rig.state.page = page(native("Go", bounds=None, resource_id="wanted", enabled=True))
    changed = page(native("Go", bounds=BOX, resource_id="other", enabled=True, clickable=True))

    def read_word(*_):
        rig.state.page = changed
        return [word()]

    rig.ocr.recognize.side_effect = read_word
    result = rig.phone.tap(selector={"text": "Go", "resource_id": "wanted"}, expect=OK)
    assert rig.state.page is changed
    assert_stopped(rig, result)


def test_new_label_cannot_erase_an_existing_fast_ocr_ambiguity(rig):
    rig.state.page = page(native(resource_id="board", enabled=True))
    within = {"resource_id": "board"}
    rig.ocr.fast_regions = True
    rig.ocr.recognize.return_value = [word("A"), word("A", (30, 15, 40, 23))]
    rig.ocr.recognize_precise.return_value = [word("A"), word("B", (50, 15, 60, 23))]
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="A", within=within)
    assert err.value.code == "AMBIGUOUS_TARGET"
    assert rig.phone.find_element(text="B", within=within).element.text == "B"
    result = rig.phone.tap(selector={"text": "A", "within": within}, expect=OK)
    assert_stopped(rig, result)


def test_unscoped_ocr_rechecks_new_duplicate_labels(rig):
    # Only pixels *outside* the original label change on the second frame.
    data = io.BytesIO()
    image = Image.new("RGB", (100, 200), "white")
    image.putpixel((52, 103), (0, 0, 0))
    image.save(data, "PNG")
    fresh = Screen.from_png(data.getvalue())
    rig.device.screen.side_effect = lambda: screen() if rig.device.screen.call_count == 1 else fresh
    rig.ocr.recognize.side_effect = lambda frame, _: (
        [word(), word("Go", (50, 100, 60, 110))] if frame is fresh else [word()]
    )
    result = rig.phone.tap(selector={"text": "Go"}, expect=OK)
    assert rig.device.screen.call_count >= 2
    assert_stopped(rig, result)


def test_incidental_screenshot_failure_cannot_erase_primary_error(rig):
    rig.state.page = page(native("A"), native("A", bounds=(5, 50, 75, 80)))
    rig.device.screen.side_effect = PhoneError("ADB_TIMEOUT", "diagnostic failure")
    result = rig.phone.tap(selector={"text": "A"}, response="compact")
    rig.device.tap.assert_not_called()
    assert result["error"]["code"] == "AMBIGUOUS_TARGET"
    assert result["error"]["details"]["total"] == 2


def test_timeout_evidence_survives_screenshot_failure(rig):
    rig.state.page = page(native("unrelated"))

    def fail():
        raise PhoneError("ADB_TIMEOUT", "diagnostic failure")

    rig.device.screen.side_effect = fail
    result = rig.phone.tap(1, 1, expect={"package": "never"}, timeout=0.1)
    rig.device.tap.assert_called_once()
    assert result["executed"] is True
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT", (
        result["error"],
        rig.device.screen.call_count,
    )


def test_invalid_ocr_geometry_never_verifies_offscreen_text(rig):
    rig.ocr.recognize.return_value = [word("Done", (120, 15, 170, 23))]
    result = rig.phone.tap(1, 1, expect={"element": {"text": "Done"}}, timeout=0.1)
    assert not result["success"], (result["status"], result["postcondition"]["element"]["bounds"])


def test_native_timeout_does_not_start_another_hierarchy_read_at_deadline(rig, monkeypatch):
    class Clock:
        now = 0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    for module in ("perception", "actions"):
        monkeypatch.setattr("phone_automation." + module + ".time", clock)
    read_at = []

    def read():
        read_at.append(clock.now)
        if clock.now < 0.1:
            return page()
        return page(native(resource_id="box"), native("Go", resource_id="go", ancestors=(0,)))

    rig.sense.poll = 0.2
    rig.ui.read.side_effect = read
    try:
        rig.phone.wait_for_element(resource_id="go", within={"resource_id": "box"}, timeout=0.1)
    except PhoneError as err:
        assert err.code == "WAIT_TIMEOUT"
    assert all(start < 0.1 for start in read_at), read_at
