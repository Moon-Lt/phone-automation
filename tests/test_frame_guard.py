import base64
from dataclasses import replace
import io
import json
from pathlib import Path

from PIL import Image
import pytest

from phone_automation.cli import Session
from phone_automation.errors import PhoneError
from phone_automation.models import Display, Page
from phone_automation.uiautomator import parse_hierarchy
from conftest import screen


CARD = {"resource_id": "card", "contains_text": "Card A"}
WITHIN = {"within": CARD}
BUTTON = {"resource_id": "open", "within": CARD}
DISPLAY = Display("demo", "demo.Main", (100, 200), "demo/demo.Main")


def node(resource, bounds, *, text="", children="", package="demo", clickable=False, enabled=True):
    return (f'<node package="{package}" resource-id="{resource}" text="{text}" bounds="{bounds}" '
            f'enabled="{str(enabled).lower()}" clickable="{str(clickable).lower()}">{children}</node>')


def scene(card="Card A", *, duplicate_card=False, duplicate_button=False, overlay="", enabled=True, extra=""):
    label = node("label", "[0,2][90,12]", text=card)
    button = node("open", "[10,24][60,54]", text="Open", clickable=True, enabled=enabled)
    block = node("card", "[0,0][95,100]", children=label + button + (button if duplicate_button else ""))
    other = node("card", "[0,105][95,190]", children=node("label", "[1,106][70,118]", text="Card A")) if duplicate_card else ""
    other_control = node("over", "[15,30][50,45]", package=overlay, clickable=True) if overlay else ""
    content = node("root", "[0,0][100,200]", children=block + other + other_control + extra)
    xml = "<hierarchy>" + content + "</hierarchy>"
    return Page(DISPLAY, parse_hierarchy(xml, DISPLAY.size), xml)


@pytest.fixture
def frames(rig):
    rig.state.page = scene()
    rig.ui.read_active.side_effect = lambda: rig.state.page
    jpeg = io.BytesIO()
    Image.new("RGB", (50, 100), "white").save(jpeg, "JPEG")
    rig.ui.preview.return_value = base64.b64encode(jpeg.getvalue()).decode("ascii")
    session = Session(str(rig.artifacts))
    session.current = rig.phone
    def request(action, **params):
        return session.handle(json.dumps({"action": action, "params": params}))
    return rig, request


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("guard", [WITHIN, BUTTON])
def test_plain_frame_can_be_guarded_at_dispatch_and_across_sessions(frames, preview, guard):
    rig, request = frames
    frame = request("get_screen", preview=preview)["result"]
    assert "page_fingerprint" not in frame
    disk = json.loads((Path(frame["path"]).parent / ("frame-" + frame["frame"] + ".json")).read_bytes())
    assert "page_fingerprint" not in disk
    assert not rig.ui.read_active.called
    new_session = Session(rig.artifacts)
    new_session.current = rig.phone
    x, y = (10, 20) if preview else (20, 40)
    request_body = {"action": "tap", "params": {"x": x, "y": y, "frame": frame["frame"], "frame_guard": guard,
                                                "expect": {"package": "demo"}}}
    assert new_session.handle(json.dumps(request_body))["ok"]
    rig.device.tap.assert_called_once_with(20, 40)
    rig.ui.read_active.assert_called_once_with()


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("strict", [True, False])
def test_identical_button_on_a_different_card_gets_zero_taps(frames, strict, preview):
    rig, request = frames
    frame = request("get_screen", preview=preview, strict_page=strict)["result"]
    assert ("page_fingerprint" in frame) == strict
    rig.state.page = scene("Card B")
    x, y = (10, 20) if preview else (20, 40)
    extra = {} if strict else {"frame_guard": BUTTON}
    reply = request("tap", x=x, y=y, frame=frame["frame"], **extra)
    assert reply["error"]["code"] == "PAGE_CHANGED"
    assert reply["result"]["executed"] is False and not reply["result"]["steps"]
    rig.device.tap.assert_not_called()


def test_strict_capture_binds_both_ends_of_image_capture(frames):
    rig, request = frames
    def change():
        rig.state.page = scene("Card B")
        return screen()
    rig.device.screen.side_effect = change
    assert request("get_screen", preview=False, strict_page=True)["error"]["code"] == "PAGE_CHANGED"
    assert not list(rig.artifacts.glob("frame-*.json"))


def test_stable_strict_frame_and_unrelated_change(frames):
    rig, request = frames
    frame = request("get_screen", preview=False, strict_page=True)["result"]
    assert frame["page_fingerprint"] == rig.state.page.fingerprint
    assert request("tap", x=20, y=40, frame=frame["frame"], frame_guard=BUTTON, expect={"package": "demo"})["ok"]
    loose = request("get_screen", preview=False)["result"]
    rig.state.page = scene(extra=node("footer", "[0,110][60,130]", text="new footer"))
    assert request("tap", x=20, y=40, frame=frame["frame"])["error"]["code"] == "PAGE_CHANGED"
    assert request("tap", x=20, y=40, frame=loose["frame"], frame_guard=BUTTON, expect={"package": "demo"})["ok"]
    assert rig.device.tap.call_count == 2


@pytest.mark.parametrize(("scene_kwargs", "guard", "point", "code"), [
    ({"duplicate_card": True}, BUTTON, (20, 40), "AMBIGUOUS_TARGET"),
    ({"duplicate_button": True}, BUTTON, (20, 40), "AMBIGUOUS_TARGET"),
    ({"enabled": False}, BUTTON, (20, 40), "PAGE_CHANGED"),
    ({"overlay": "android"}, BUTTON, (20, 40), "PAGE_CHANGED"),
    ({"overlay": "demo"}, BUTTON, (20, 40), "AMBIGUOUS_TARGET"),
    ({}, BUTTON, (60, 40), "PAGE_CHANGED"),
    ({}, WITHIN, (20, 100), "PAGE_CHANGED"),
])
def test_missing_ambiguous_disabled_overlapped_and_edge_points(frames, scene_kwargs, guard, point, code):
    rig, request = frames
    frame = request("get_screen", preview=False)["result"]
    rig.state.page = scene(**scene_kwargs)
    reply = request("tap", x=point[0], y=point[1], frame=frame["frame"], frame_guard=guard)
    assert reply["error"]["code"] == code
    assert not reply["result"]["steps"] and reply["result"]["executed"] is False
    rig.device.tap.assert_not_called()


def test_live_guard_reads_after_visual_check(frames):
    rig, request = frames
    frame = request("get_screen", preview=False)["result"]
    def change():
        rig.state.page = scene("Card B")
        return screen()
    rig.device.screen.side_effect = change
    assert request("tap", x=20, y=40, frame=frame["frame"], frame_guard=BUTTON)["error"]["code"] == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("active", ["unsupported", "no_roots", "foreign_root", "foreign_focus"])
def test_active_window_failures_do_not_fall_back(frames, active):
    rig, request = frames
    frame = request("get_screen", preview=False)["result"]
    if active == "unsupported":
        rig.ui.read_active.side_effect = PhoneError("ACTIVE_WINDOW_UNSUPPORTED", "missing")
    elif active == "no_roots":
        rig.ui.read_active.side_effect = lambda: Page(DISPLAY, [], "<hierarchy/>")
    elif active == "foreign_root":
        root = replace(rig.state.page.elements[0], package="other")
        rig.ui.read_active.side_effect = lambda: Page(DISPLAY, [root, *rig.state.page.elements[1:]], "")
    else:
        rig.state.page.display = replace(DISPLAY, focused_window="other/other.Dialog")
    reply = request("tap", x=20, y=40, frame=frame["frame"], frame_guard=BUTTON)
    assert reply["error"]["code"] == ("ACTIVE_WINDOW_UNSUPPORTED" if active == "unsupported" else "PAGE_CHANGED")
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("params", [{"x": 4, "y": 5, "frame_guard": BUTTON},
                                    {"selector": {"text": "Open"}, "frame_guard": BUTTON},
                                    {"x": 4, "y": 5, "frame": "a" * 64, "frame_guard": {"hint": "red"}},
                                    {"x": 4, "y": 5, "frame": "a" * 64, "frame_guard": {}}])
def test_frame_guard_contract_requires_frame_and_native_conditions(frames, params):
    rig, request = frames
    assert request("tap", **params)["error"]["code"] == "INVALID_ARGUMENT"
    rig.device.tap.assert_not_called()
