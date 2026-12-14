"""Late identity changes during RPCs, keyboard setup and capture."""

from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page

from phone_automation.adb import Device
from phone_automation.errors import PhoneError
from phone_automation.models import Selector

A = native("Alpha", resource_id="id/edit", class_name="android.widget.EditText",
           focused=True, editable=True, enabled=True)
SCREEN = replace(page().display, user_id=0, window_id="abc", activity_id="def")
OTHER = replace(SCREEN, user_id=10, window_id="xyz")


def test_ime_setup_rebinds_text_selector(rig):
    rig.state.page = replace(page(A), display=SCREEN)
    b = replace(A, text="Beta", bounds=(4, 60, 60, 80))
    rig.device.set_text.side_effect = PhoneError("SET_TEXT_UNSUPPORTED", "refused", dispatched=False)
    adb = Device(Mock(), "offline")
    adb.display = lambda: rig.state.page.display

    @contextmanager
    def keyboard(expected):
        rig.state.page = replace(page(b), display=SCREEN)
        yield "0"

    adb._bound_keyboard = keyboard

    def rpc(method, params):
        assert method == "count"
        return int(params[0].get("text", b.text) == b.text)

    def broadcast(*args, **kwargs):
        rig.state.page = replace(page(replace(b, text="NEW")), display=SCREEN)

    adb.rpc_once = rpc
    adb._keyboard_broadcast = Mock(side_effect=broadcast)
    rig.device.input_text.side_effect = adb.input_text
    result = rig.phone.set_text("NEW", selector={"text": "Alpha"}, timeout=.1)
    assert not adb._keyboard_broadcast.called and not result["executed"], result["status"]


def test_unicode_readback_must_not_cross_users(rig):
    rig.state.page = replace(page(A), display=SCREEN)

    def read(editor):
        rig.state.page = replace(rig.state.page, display=OTHER)
        return "\U0001f9ea"

    rig.device.editor_text.side_effect = read
    result = rig.phone.set_text("\U0001f9ea", selector={"text": "Alpha"}, timeout=.1)
    assert result["executed"] and not result["success"]


@pytest.mark.parametrize("operation", ["set_text", "click_if_checked"])
def test_user_changes_during_native_count(operation):
    adb = Device(Mock(), "offline")
    current = SCREEN
    adb.display = lambda: current
    mutations = []

    def rpc(method, params):
        nonlocal current
        if method == "count":
            current = OTHER
            return 1
        mutations.append(method)
        return True

    adb.rpc_once = rpc
    with pytest.raises(PhoneError) as exc:
        if operation == "set_text":
            adb.set_text(A, "X", SCREEN)
        else:
            toggle = native("Go", resource_id="id/toggle", class_name="Switch", checked=False,
                            enabled=True, clickable=True, checkable=True)
            adb.click_if_checked(toggle, Selector(text="Go"), replace(page(toggle), display=SCREEN))
    assert exc.value.code == "PAGE_CHANGED" and exc.value.details["dispatched"] is False
    assert not mutations


@pytest.mark.parametrize("kind", ["hidden", "foreign"])
def test_control_in_hidden_or_foreign_subtree(rig, kind):
    parent = native("parent", bounds=(1, 1, 5, 5), ancestors=(0,))
    parent = replace(parent, visible=False) if kind == "hidden" else replace(parent, package="foreign")
    child = native("child", ancestors=(0, 1), resource_id="id/child", clickable=True, enabled=True)
    rig.state.page = page(native("root"), parent, child)
    result = rig.phone.tap(selector={"resource_id": "id/child"}, expect={"package": "demo"}, timeout=.1)
    assert not rig.device.tap.called and result["executed"] is False


def test_multi_display_strict_snapshot_needs_default_window_identity(rig):
    dump = """DisplayContent
  mDisplayId=1
  init=100x200 cur=100x200 app=100x190
  mCurrentFocus=Window{a123 u0 demo/demo.Main}
  mFocusedApp=ActivityRecord{b456 u0 demo/.Main t13}
  mDisplayId=0
  init=100x200 cur=100x200 app=100x190
  mCurrentFocus=Window{a124 u0 demo/demo.Main}
  mFocusedApp=ActivityRecord{b457 u0 demo/.Main t15}"""
    adb = Device(Mock(), "offline")
    adb.shell = Mock(return_value=dump)
    rig.state.page = replace(page(native("Go", clickable=True, enabled=True)), display=adb.display())
    assert rig.state.page.display.window_id == "a124" and rig.state.page.display.activity_id == "b457"
    assert adb.window_guard is None
    first = rig.phone.observe(require_window=True)
    adb.shell.return_value = dump.replace("a124", "x999").replace("b457", "z999")
    rig.state.page = replace(rig.state.page, display=adb.display())
    result = rig.phone.tap(ref="e1", snapshot=first["snapshot"], expect={"package": "demo"}, timeout=.1)
    assert not rig.device.tap.called and not result["executed"]


def test_home_resolution_changes_user_after_capture(rig):
    rig.state.page = replace(page(A), display=SCREEN)

    def resolve():
        rig.state.page = replace(rig.state.page, display=OTHER)
        return "demo/.Main"

    rig.device.component.side_effect = resolve
    result = rig.phone.press_key("HOME", capture=True, timeout=.1)
    assert not rig.device.key.called and not result["executed"]
