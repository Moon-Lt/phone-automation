"""Final observation checks on offline screen, hierarchy and OCR adapters."""
import io
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import native, page, screen
from PIL import Image

from phone_automation.errors import PhoneError
from phone_automation.frames import frame_point
from phone_automation.models import Element, Screen, Selector
from phone_automation.vision import VisionTarget

BOX = (10, 15, 20, 25)
WORD = Element("ocr", BOX, text="Save", confidence=.97)


def changed_frame(point):
    image = Image.new("RGB", (100, 200), "white")
    image.putpixel(point, (0, 0, 0))
    stream = io.BytesIO()
    image.save(stream, "PNG")
    return Screen.from_png(stream.getvalue())


def card(offset=0, label="Save"):
    root = native(resource_id="root", bounds=(0, 0, 100, 150))
    panel = native("Draft", resource_id="card", enabled=True, ancestors=(offset,))
    button = native(label, BOX, resource_id="action", enabled=True, clickable=True, ancestors=(offset, offset+1))
    return root, panel, button


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("change", ["unrelated_root", "same_id_rebound", "ambiguous_root"])
def test_projection_confirms_the_correct_active_branch(rig, strict, change):
    active = page(*card())
    rig.ui.read_active.return_value = active
    token = rig.phone.get_screen(preview=False, strict_page=strict)["frame"]
    # A same-package root above the active subtree shifts every ancestor index.
    other = native("Elsewhere", bounds=(0, 160, 90, 190))
    if change == "ambiguous_root":
        other = card()[0]
    label = "Delete" if change == "same_id_rebound" else "Save"
    rig.state.page = page(other, *card(1, label))
    guard = None if strict else {"resource_id": "action", "within": {"resource_id": "card", "contains_text": "Draft"}}
    if change == "unrelated_root":
        assert frame_point(rig.sense, token, (15, 18), active.display, guard=guard) == (15, 18)
    else:
        with pytest.raises(PhoneError) as err:
            frame_point(rig.sense, token, (15, 18), active.display, guard=guard)
        assert err.value.code == "PAGE_CHANGED"


def test_frame_guard_for_parent_does_not_authorize_a_nested_button(rig):
    rig.state.page = page(*card())
    rig.ui.read_active.return_value = rig.state.page
    token = rig.phone.get_screen(preview=False)["frame"]
    result = rig.phone.tap(x=15, y=18, frame=token, frame_guard={"resource_id": "card"})
    assert result["error"]["code"] == "AMBIGUOUS_TARGET"
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("source", ["screen", "ocr", "vision"])
def test_frame_cannot_cross_adb_servers_for_the_same_serial(rig, source):
    rig.device.identity_key = "host-A/serial"
    if source == "vision":
        with pytest.raises(PhoneError) as err:
            rig.phone.find_element(hint="star")
        token = err.value.as_dict()["details"]["vision_request"]["frame"]
    elif source == "screen":
        token = rig.phone.get_screen(preview=False)["frame"]
    else:
        token = rig.phone.read_ocr()["frame"]
    display = rig.state.page.display
    assert frame_point(rig.sense, token, (15, 18), display) == (15, 18)
    rig.device.identity_key = "host-B/serial"
    with pytest.raises(PhoneError) as changed:
        frame_point(rig.sense, token, (15, 18), display)
    assert changed.value.code == "PAGE_CHANGED"


@pytest.mark.parametrize("bounds", [None, (1, 2), (-1, 0, 50, 25), (3, 4, 101, 10),
                                    (2, 2, 2, 8), (1, 3, 8, 2), (True, 3, 8, 9), (1.5, 2, 3, 4)])
def test_external_ocr_rejects_invalid_geometry_and_does_not_cache_it(rig, bounds):
    rig.ocr.recognize.side_effect = [[replace(WORD, bounds=bounds)], [WORD]]
    with pytest.raises(PhoneError) as err:
        rig.phone.read_ocr()
    assert err.value.code == "OCR_INVALID"
    assert not list(rig.artifacts.glob("frame-*"))
    assert rig.phone.read_ocr()["elements"] == [WORD.public()]


def test_stable_unbounded_native_anchor_can_be_confirmed(rig):
    rig.state.page = page(native("Save", bounds=None, resource_id="save", enabled=True))
    rig.ocr.recognize.return_value = [WORD]
    result = rig.phone.tap(selector={"text": "Save", "resource_id": "save"}, expect={"package": "demo"})
    assert result["success"] and result["target"]["source"] == "uiautomator2+ocr"
    rig.device.tap.assert_called_once_with(15, 20)


@pytest.mark.parametrize("anchored", [True, False])
@pytest.mark.parametrize("duplicate", [True, False])
def test_changed_ocr_area_is_rechecked_at_its_original_extent(rig, anchored, duplicate):
    board = native(resource_id="board", enabled=True)
    rig.state.page = page(board)
    query = Selector(text="Save", resource_id="board" if anchored else "")
    rig.ocr.recognize.return_value = [WORD]
    match = rig.sense.find(query)
    new_frame = changed_frame((50, 20))
    rig.device.screen.side_effect = lambda: new_frame
    if duplicate:
        rig.ocr.recognize.return_value = [WORD, replace(WORD, bounds=(42, 15, 62, 25))]
        with pytest.raises(PhoneError) as err:
            rig.sense.guard(match, query)
        assert err.value.code == "AMBIGUOUS_TARGET"
    else:
        assert rig.sense.guard(match, query).screen is new_frame
    assert rig.ocr.recognize.call_count == 2
    rig.ocr.recognize.assert_called_with(new_frame, board.bounds if anchored else None)


def test_vision_reply_is_invalidated_by_changed_search_pixels(rig):
    rig.sense.vision = Mock()
    rig.sense.vision.locate.return_value = VisionTarget("star", BOX, .95)
    match = rig.sense.find(Selector(hint="star"))
    rig.device.screen.side_effect = lambda: changed_frame((70, 130))
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(match, Selector(hint="star"))
    assert err.value.code == "PAGE_CHANGED"
    rig.sense.vision.locate.assert_called_once()


@pytest.mark.parametrize("scroll", [False, True])
def test_ocr_cannot_bind_a_label_on_a_separate_root_to_a_container(rig, scroll):
    root = native(resource_id="root", bounds=(0, 0, 100, 200))
    board = native(resource_id="board", enabled=True, scrollable=True, ancestors=(0,))
    rig.state.page = page(root, board, native("Save", BOX))
    rig.ocr.recognize.return_value = [WORD]
    if scroll:
        result = rig.phone.scroll_to({"text": "Save"}, container={"resource_id": "board"}, max_swipes=0)
    else:
        result = rig.phone.tap(selector={"text": "Save", "within": {"resource_id": "board"}})
    assert result["error"]["code"] == "AMBIGUOUS_TARGET"
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("provider", ["ocr", "vision"])
def test_read_only_lookup_checks_the_final_overlay(rig, provider):
    def locate(*args):
        rig.state.page = page(replace(native("IME"), package="keyboard"))
        return [WORD] if provider == "ocr" else VisionTarget("Save", BOX, .98)

    if provider == "ocr":
        rig.ocr.recognize.side_effect = locate
    else:
        rig.sense.vision = Mock()
        rig.sense.vision.locate.side_effect = locate
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="Save")
    assert err.value.code == "PAGE_CHANGED"


def test_guard_does_not_start_another_read_after_capture_exhausts_budget(rig, monkeypatch):
    query = Selector(text="Save")
    rig.ocr.recognize.return_value = [WORD]
    match = rig.sense.find(query)
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now)
    monkeypatch.setattr("phone_automation.perception.time", clock)
    rig.ui.read.reset_mock()

    def capture():
        clock.now = 1
        return screen()

    rig.device.screen.side_effect = capture
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(match, query, deadline=1)
    assert err.value.code == "PAGE_UNSTABLE"
    rig.ui.read.assert_not_called()
