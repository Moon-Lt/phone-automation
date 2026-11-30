from dataclasses import replace
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from phone_automation.errors import PhoneError
from phone_automation.models import Element
from phone_automation.runtime import inserted

from conftest import native, page, screen


def test_handle_relocates_and_returns_current_postcondition(rig):
    original = native("Go", resource_id="demo:id/button")
    rig.state.page = page(original)
    handle = rig.phone.find_element(resource_id=original.resource_id)
    rig.state.page = page(replace(original, bounds=(25, 40, 65, 70)))
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", page(native("Done")))
    result = handle.click(expect={"element": {"text": "Done"}}, capture=True)
    rig.device.tap.assert_called_once_with(45, 55)
    assert result["status"] == "verified" and result["success"] and result["executed"]
    assert result["before"]["fingerprint"] != result["after"]["fingerprint"]
    assert result["postcondition"]["element"]["text"] == "Done" and result["target"]["route"] == ["uiautomator2"]
    assert all(Path(p).is_file() for p in result["screenshots"].values())
    rig.ocr.recognize.assert_not_called()


def test_after_state_uses_second_native_observation_during_verification(rig):
    ready = page(native("Ready"))
    rig.ui.read.side_effect = [page(native("Before")), page(), ready]
    result = rig.phone.tap(8, 12, expect={"element": {"text": "Ready"}, "package": "demo"})
    assert result["success"] and result["after"]["fingerprint"] == ready.fingerprint
    rig.device.screen.assert_not_called()


def test_handle_cannot_act_on_similarly_named_control_in_another_app(rig):
    rig.state.page = page(native("Confirm"))
    handle = rig.phone.find_element(text="Confirm")
    rig.state.page = page(native("Confirm"), package="another", activity="another.Main")
    result = handle.click()
    assert result["error"]["code"] == "PAGE_CHANGED" and result["executed"] is False
    rig.device.tap.assert_not_called()


def test_visual_postcondition_includes_screen_and_ocr_source(rig):
    rig.ocr.recognize.return_value = [Element("ocr", (2, 10, 50, 35), text="Complete", confidence=0.95)]
    result = rig.phone.tap(8, 12, expect={"element": {"text": "Complete"}})
    assert result["success"] and result["postcondition"]["route"][-1] == "ocr"
    assert Path(result["screenshots"]["after"]).is_file()


def test_observed_change_and_no_effect_never_claim_semantic_success(rig):
    rig.state.page = page(native("Before"))
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", page(native("New")))
    result = rig.phone.tap(5, 9, timeout=0.1)
    assert result["status"] == "observed_change" and result["success"] is None
    result = rig.phone.tap(5, 9, timeout=0.1)
    assert result["executed"] is True and result["success"] is None
    assert result["error"]["code"] == "NO_CONFIRMATION"
    assert Path(result["screenshots"]["after"]).is_file()


def test_unmet_expectation_and_lost_ack_never_replay(rig):
    result = rig.phone.tap(5, 9, timeout=0.1, expect={"element": {"text": "Absent"}})
    assert result["success"] is False and result["executed"] is True
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT" and result["after"]
    rig.device.tap.assert_called_once_with(5, 9)
    rig.device.tap.side_effect = PhoneError("ADB_TIMEOUT", "Lost receipt", retryable=True)
    result = rig.phone.tap(5, 9)
    assert result["executed"] is None and result["success"] is None and result["status"] == "unverified"
    assert len(result["steps"]) == 1 and result["steps"][0]["acknowledged"] is None


def test_out_of_bounds_and_stale_visual_do_not_touch_device(rig):
    assert rig.phone.tap(100, 0)["error"]["code"] == "OUT_OF_BOUNDS"
    assert rig.phone.swipe((0, 0), (100, 150))["error"]["code"] == "OUT_OF_BOUNDS"
    rig.ocr.recognize.return_value = [Element("ocr", (2, 15, 40, 35), text="Go")]
    rig.device.screen.side_effect = [screen(), screen("black"), screen("black")]
    result = rig.phone.tap(selector={"text": "Go"})
    assert result["error"]["code"] == "PAGE_CHANGED" and result["executed"] is False
    rig.device.tap.assert_not_called()
    rig.device.swipe.assert_not_called()


def test_scroll_respects_identified_container(rig):
    rig.state.page = page(native(bounds=(10, 40, 90, 160), resource_id="demo:id/rows", scrollable=True))
    rig.device.swipe.side_effect = lambda *_: setattr(rig.state, "page", page(native("Later")))
    result = rig.phone.scroll("down", selector={"resource_id": "demo:id/rows"}, expect={"element": {"text": "Later"}})
    rig.device.swipe.assert_called_once_with((50, 130), (50, 70), 400)
    assert result["success"] is True


def test_input_verification_checks_the_same_editor(rig):
    edit = native("abc", class_name="android.widget.EditText", resource_id="demo:id/input", focused=True, editable=True)
    rig.state.page = page(edit)
    binding = Mock()
    rig.device.bound_editor.side_effect = lambda editor: nullcontext(binding)
    binding.commit.side_effect = lambda text: setattr(rig.state, "page", page(edit, native(text)))
    result = rig.phone.input_text("hello", selector={"resource_id": edit.resource_id}, timeout=0.1)
    assert result["success"] is None and result["error"]["code"] == "NO_CONFIRMATION"
    binding.commit.side_effect = lambda text: setattr(rig.state, "page", page(replace(edit, text="a" + text + "bc")))
    result = rig.phone.input_text("hello", selector={"resource_id": edit.resource_id})
    assert result["success"] and result["evidence"] == "text_observed_in_target_editor"
    rig.device.set_text.assert_not_called()


@pytest.mark.parametrize("value", ["全新文案 ★\n第二行", ""])
def test_set_text_replaces_entire_field_with_one_native_write(rig, value):
    edit = native("旧文案", class_name="android.widget.EditText", resource_id="demo:id/input", editable=True)
    rig.state.page = page(edit)
    rig.device.set_text.side_effect = lambda _, text, *args, **kwargs: setattr(
        rig.state, "page", page(replace(edit, text=text))
    )
    result = rig.phone.find_element(resource_id=edit.resource_id).set_text(value)
    assert result["success"] and result["executed"]
    assert result["steps"] == [{"operation": "set_text", "acknowledged": True,
                                "method": "uiautomator2.set_text", "character_count": len(value)}]
    assert result["text_verification"]["matched"] is True
    assert result["after"]["elements"][0]["text"] == value
    rig.device.set_text.assert_called_once()
    rig.device.tap.assert_not_called()
    rig.device.input_text.assert_not_called()


def test_set_text_reads_emoji_without_xml_substitution(rig):
    edit = native("before", class_name="android.widget.EditText", resource_id="demo:id/input", editable=True)
    rig.state.page = page(edit)
    value = "新文案 🧪"
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(
        rig.state, "page", page(replace(edit, text="新文案 ..", focused=True))
    )
    rig.device.editor_text.return_value = value
    result = rig.phone.set_text(value, selector={"resource_id": edit.resource_id},
                                expect={"element": {"resource_id": edit.resource_id, "text": value}})
    assert result["success"] and result["text_verification"]["source"] == "uiautomator2.get_text"
    assert result["after"]["elements"][0]["text"] == value
    assert result["postcondition"]["element"]["text"] == value
    rig.ocr.recognize.assert_not_called()


def test_set_text_with_truncated_readback_cannot_verify_by_package_alone(rig):
    edit = native("before", class_name="android.widget.EditText", resource_id="demo:id/input", focused=True, editable=True)
    rig.state.page = page(edit)
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(rig.state, "page", page(replace(edit, text="cut")))
    result = rig.phone.set_text("cut off", expect={"package": "demo"}, timeout=0.1)
    assert result["executed"] is True and result["status"] == "unverified"
    assert result["error"]["code"] == "TEXT_NOT_VERIFIED"
    assert result["text_verification"]["matched"] is False
    rig.device.set_text.assert_called_once()
    rig.device.input_text.assert_not_called()


@pytest.mark.parametrize("same_page", [True, False])
def test_set_text_falls_back_only_with_same_editor_after_explicit_rejection(rig, same_page):
    edit = native("before", class_name="android.widget.EditText", resource_id="demo:id/input", focused=True, editable=True)
    rig.state.page = page(edit)
    def rejected(*args, **kwargs):
        if not same_page:
            rig.state.page = page(edit, activity="demo.Other")
        raise PhoneError("SET_TEXT_UNSUPPORTED", "Rejected", dispatched=False)

    rig.device.set_text.side_effect = rejected
    rig.device.input_text.side_effect = lambda text, **kwargs: setattr(rig.state, "page", page(replace(edit, text=text)))
    result = rig.phone.set_text("全新文案")
    assert result["steps"][0]["acknowledged"] is False
    rig.device.set_text.assert_called_once()
    if same_page:
        assert result["success"] and result["steps"][-1]["method"] == "adb_ime.set_text"
        rig.device.input_text.assert_called_once_with("全新文案", expected_package="demo", replace_editor=edit)
    else:
        assert result["error"]["code"] == "PAGE_CHANGED" and result["executed"] is False
        rig.device.input_text.assert_not_called()


def test_uncertain_set_text_does_not_fall_back(rig):
    edit = native("before", class_name="android.widget.EditText", resource_id="demo:id/input", focused=True, editable=True)
    rig.state.page = page(edit)
    rig.device.set_text.side_effect = PhoneError("UI_RPC_ERROR", "Lost reply")
    result = rig.phone.set_text("新稿")
    assert result["status"] == "unverified" and result["executed"] is None
    assert result["error"]["code"] == "UI_RPC_ERROR"
    rig.device.set_text.assert_called_once()
    rig.device.input_text.assert_not_called()


def test_read_failure_after_dispatch_is_indeterminate(rig):
    rig.ui.read.side_effect = [page(), PhoneError("DEVICE_DISCONNECTED", "unplugged")]
    result = rig.phone.press_key("BACK")
    assert result["executed"] and result["success"] is None and result["after"] is None
    assert result["error"]["code"] == "DEVICE_DISCONNECTED" and result["before"]
    rig.device.screen.assert_not_called()


def test_app_behind_lock_or_another_focused_window_is_not_verified(rig):
    rig.state.page = page(native("Private window"))
    rig.state.page.display = replace(rig.state.page.display, focused_window="NotificationShade")
    result = rig.phone.launch_app("demo", timeout=0.1)
    assert result["success"] is False and result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert not replace(rig.state.page.display, focused_window="permission.ui/.Dialog").shows_package("demo")


@pytest.mark.parametrize(("old", "new", "text", "matched"), [
    ("abc", "a中文bc", "中文", True), ("replace me", "replacement", "replacement", True),
    ("hello", "hello", "hello", False), ("hello x", "hello y", "hello", False)])
def test_insert_and_selection_replacement(old, new, text, matched):
    assert inserted(old, new, text) is matched
