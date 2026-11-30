from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from phone_automation.errors import PhoneError
from phone_automation.models import Element, Selector
from phone_automation.uiautomator import UIAutomator, parse_hierarchy
from phone_automation.vision import VisionTarget

from conftest import native, page, screen


def test_native_fast_path_and_ambiguity(rig):
    btn = native("Search", resource_id="demo:id/go", class_name="android.widget.Button", description="Open search")
    rig.state.page = page(btn, native("Search", bounds=(5, 55, 50, 90)))
    target = rig.phone.find_element(resource_id="demo:id/go", class_name="android.widget.Button", description="Open search")
    assert target.element == btn and target.route == ["uiautomator2"]
    with pytest.raises(PhoneError, match="Multiple visible") as err:
        rig.phone.find_element(text="Search")
    assert err.value.code == "AMBIGUOUS_TARGET" and rig.ui.read.call_count == 2
    rig.ocr.recognize.assert_not_called()
    rig.device.screen.assert_not_called()


@pytest.mark.parametrize("code", ["DEVICE_DISCONNECTED", "DEVICE_UNAUTHORIZED", "ADB_TIMEOUT", "UI_UNAVAILABLE", "UI_INVALID_HIERARCHY"])
def test_read_errors_do_not_trigger_ocr(rig, code):
    rig.ui.read.side_effect = PhoneError(code, "unavailable")
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="Search")
    assert err.value.code == code
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()


@pytest.mark.parametrize("connected", [False, True])
def test_real_ui_adapter_classifies_rpc_failure(rig, connected):
    ui = UIAutomator(rig.device)
    ui._client = Mock()
    ui._client.jsonrpc.dumpWindowHierarchy.side_effect = TimeoutError()
    if not connected:
        rig.device.check_online.side_effect = PhoneError("DEVICE_DISCONNECTED", "offline")
    with pytest.raises(PhoneError) as err:
        ui.read()
    assert err.value.code == ("UI_UNAVAILABLE" if connected else "DEVICE_DISCONNECTED")


def test_transient_empty_and_loading_retry_the_native_tree(rig):
    loading = page(native(class_name="android.widget.ProgressBar"))
    ready = page(native("Found"))
    rig.ui.read.side_effect = [page(), loading, ready]
    assert rig.phone.wait_for_element(text="Found", timeout=0.3).element.text == "Found"
    rig.device.screen.assert_not_called()


def test_persistent_loading_and_changing_pages_stay_out_of_ocr(rig):
    rig.state.page = page(native(class_name="android.widget.ProgressBar"))
    frames = (screen("white"), screen("black"))
    rig.device.screen.side_effect = lambda: frames[rig.device.screen.call_count % 2]
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="Missing")
    assert err.value.code == "PAGE_LOADING"
    assert rig.device.screen.call_count >= 2
    rig.device.screen.reset_mock()
    rig.ui.read.side_effect = lambda: page(native(str(rig.ui.read.call_count)))
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(text="Missing")
    assert err.value.code == "PAGE_UNSTABLE"
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()


def test_stable_empty_tree_uses_ocr_once_per_identical_frame(rig):
    word = Element("ocr", (10, 20, 36, 35), text="搜索", confidence=0.98)
    rig.ocr.recognize.return_value = [word]
    for _ in range(2):
        hit = rig.phone.find_element(text="搜索")
        assert hit.element == word and hit.route == ["uiautomator2", "ocr"]
    assert rig.ocr.recognize.call_count == 1


def test_partial_tree_preserves_id_and_uses_recognized_hitbox(rig):
    anchor = native("Sea", resource_id="demo:id/canvas", class_name="Canvas", clickable=True)
    rig.state.page = page(anchor)
    rig.ocr.recognize.return_value = [Element("ocr", (12, 14, 35, 27), text="Search", confidence=0.96)]
    hit = rig.phone.find_element(resource_id=anchor.resource_id, text="Search")
    assert hit.route[-1] == "ocr_region" and rig.ocr.recognize.call_args.args[1] == anchor.bounds
    assert (hit.element.bounds, hit.element.native_bounds) == ((12, 14, 35, 27), anchor.bounds)
    assert hit.element.clickable and hit.element.class_name == anchor.class_name


@pytest.mark.parametrize("selector", [{"resource_id": "missing", "text": "Search"},
                                      {"resource_id": "demo:id/canvas", "text": "New"},
                                      {"description": "Search"}])
def test_ocr_does_not_invent_structural_fields(rig, selector):
    rig.state.page = page(native("Other", resource_id="demo:id/canvas"))
    rig.ocr.recognize.return_value = [Element("ocr", (10, 14, 35, 27), text=selector.get("text", "Search"))]
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(**selector)
    assert err.value.code == "VISION_REQUIRED"
    request = err.value.as_dict()["details"]["vision_request"]
    assert request["selector"] == selector and Path(request["screenshot"]).is_file()


def test_vision_provider_receives_png_and_hint_after_ocr(rig):
    provider = rig.sense.vision = Mock()
    provider.locate.return_value = VisionTarget("violet triangle", (4, 8, 25, 41), 0.9)
    target = rig.phone.find_element(hint="violet triangle")
    req = provider.locate.call_args.args[0]
    assert req.screen.png.startswith(b"\x89PNG") and req.task == "violet triangle"
    assert target.route == ["uiautomator2", "ocr", "vision"] and target.element.source == "vision"
    provider.locate.return_value = VisionTarget("offscreen", (4, 8, 125, 41), 0.95)
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(hint="triangle")
    assert err.value.code == "VISION_INVALID"
    provider.locate.return_value = VisionTarget("uncertain", (4, 8, 25, 41), 0.51)
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(hint="triangle")
    assert err.value.code == "VISION_REQUIRED"


def test_ocr_failure_still_provides_vision_request(rig):
    rig.ocr.recognize.side_effect = RuntimeError("backend failed")
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(hint="colored icon")
    assert err.value.code == "VISION_REQUIRED" and err.value.details["ocr_error"]["code"] == "OCR_UNAVAILABLE"


def test_vision_handoff_reports_artifact_write_error(rig):
    file = rig.artifacts / "not-a-directory"
    file.write_bytes(b"occupied")
    rig.sense.artifacts = file
    with pytest.raises(PhoneError) as err:
        rig.phone.find_element(hint="missing icon")
    request = err.value.as_dict()["details"]["vision_request"]
    assert request["screenshot"] is None and request["artifact_error"]["code"] == "ARTIFACT_ERROR"


def test_wait_survives_missing_target_and_reports_timeout(rig):
    def words(*_):
        rig.state.page = page(native("Later"))
        return []
    rig.ocr.recognize.side_effect = words
    assert rig.phone.wait_for_element(text="Later", timeout=0.5).route == ["uiautomator2"]
    with pytest.raises(PhoneError) as err:
        rig.phone.wait_for_element(text="Absent", timeout=0.1)
    assert err.value.code == "WAIT_TIMEOUT"
    assert "vision_request" in err.value.details["last_observation"]["details"]


def test_stale_native_and_visual_targets_cannot_dispatch(rig):
    btn = native("Search")
    rig.state.page = page(btn)
    selector = Selector(text="Search")
    target = rig.sense.find(selector)
    rig.state.page = page(replace(btn, bounds=(0, 80, 60, 111)))
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(target, selector)
    assert err.value.code == "PAGE_CHANGED"
    rig.state.page = page()
    rig.ocr.recognize.return_value = [Element("ocr", (2, 10, 50, 20), text="Search")]
    target = rig.sense.find(selector)
    rig.device.screen.side_effect = lambda: screen("black")
    with pytest.raises(PhoneError) as err:
        rig.sense.guard(target, selector)
    assert err.value.code == "PAGE_CHANGED"
    rig.device.tap.assert_not_called()


def test_hierarchy_coordinates_visibility_editability_and_invalid_xml():
    xml = '<hierarchy><node class="android.widget.EditText" resource-id="x" content-desc="editor" bounds="[-8,3][20,25]" enabled="true"/><node bounds="[10,201][20,300]"/><node visible-to-user="false" bounds="[1,2][10,20]"/></hierarchy>'
    edit, outside, hidden = parse_hierarchy(xml, (100, 200))
    assert (edit.bounds, edit.editable, edit.enabled, edit.description) == ((0, 3, 20, 25), True, True, "editor")
    assert not outside.visible and not hidden.visible
    with pytest.raises(PhoneError) as err:
        parse_hierarchy("<invalid", (100, 200))
    assert err.value.code == "UI_INVALID_HIERARCHY"
