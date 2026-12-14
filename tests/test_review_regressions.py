"""RC1 negative tests. Run from the repository root. No phone or live ADB is used."""

import io
import json
import sys
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from conftest import native, page, screen
from test_bound_input import fake_device

from phone_automation import cli
from phone_automation.adb import IME, Device
from phone_automation.bound_input import bound_editor
from phone_automation.errors import PhoneError


def test_set_text_never_falls_back_to_a_different_field(rig):
    a = native(
        "",
        resource_id="demo:id/edit",
        class_name="android.widget.EditText",
        description="A",
        focused=True,
        enabled=True,
        editable=True,
    )
    b = replace(a, description="B", bounds=(1, 60, 77, 99))
    rig.state.page = page(a)

    def reject(*args, **kwargs):
        rig.state.page = page(b)
        raise PhoneError("SET_TEXT_UNSUPPORTED", "declined", dispatched=False)

    def commit(value, **kwargs):
        rig.state.page = page(replace(kwargs["replace_editor"], text=value))

    rig.device.set_text.side_effect = reject
    rig.device.input_text.side_effect = commit
    result = rig.phone.set_text("new", selector={"description": "A"}, timeout=0.1)
    assert not rig.device.input_text.called and result["success"] is not True, (
        result["status"],
        result["target"]["description"],
        result["after"]["elements"][0]["description"],
    )


def test_candidate_guard_rechecks_new_keyboard(rig):
    button = native(
        "Go", resource_id="demo:id/go", class_name="Button", enabled=True, focused=False, clickable=True
    )
    overlay = replace(native("IME", clickable=True), package="keyboard")
    rig.state.page = page(button)

    def candidate(_):
        rig.state.page = page(button, overlay)
        return [
            {
                "visibleBounds": {"left": 5, "top": 10, "right": 75, "bottom": 40},
                "packageName": "demo",
                "className": "Button",
                "enabled": True,
                "focused": False,
                "clickable": True,
                "text": "Go",
                "resourceName": "demo:id/go",
            }
        ]

    rig.ui.candidates.side_effect = candidate

    def on_tap(*args):
        rig.state.page.guard_point(args, button)

    rig.device.tap.side_effect = on_tap
    rig.phone.tap(selector={"resource_id": button.resource_id}, expect={"package": "demo"}, timeout=0.1)
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize(
    "method,command,args",
    [("tap", "tap", [6, 8]), ("swipe", "swipe", [[6, 8], [6, 99]]), ("press_key", "key", ["ENTER"])],
)
def test_user_change_during_capture_blocks_dispatch(rig, method, command, args):
    previous = page(native("Ready"))
    previous.display = replace(previous.display, user_id=0)
    rig.state.page = previous

    def capture():
        rig.state.page = replace(previous, display=replace(previous.display, user_id=10))
        return screen()

    rig.device.screen.side_effect = capture
    getattr(rig.phone, method)(*args, capture=True, expect={"package": "demo"}, timeout=0.1)
    getattr(rig.device, command).assert_not_called()


def test_mismatched_android_user_never_receives_editor_action(rig):
    helper, _ = fake_device()
    helper.current_user.return_value = "10"
    edit = native(
        "hi",
        resource_id="demo:id/query",
        class_name="android.widget.EditText",
        editable=True,
        enabled=True,
        focused=True,
    )
    before = page(edit)
    before.display = replace(before.display, user_id=0)
    rig.state.page = before
    rig.device.bound_editor.side_effect = lambda editor: bound_editor(helper, editor)
    res = rig.phone.editor_action(
        "send", selector={"resource_id": edit.resource_id}, expect={"package": "demo"}, timeout=0.1
    )
    actions = [c.kwargs["operation"] for c in helper.shell.call_args_list]
    assert (
        "bound_input_commit" not in actions and "select_bound_ime" not in actions and not res["success"]
    )


def test_input_ack_survives_restore_timeout(rig):
    real = Device(Mock(), rig.device.serial)
    rig.state.page = page(
        native(
            "old",
            resource_id="demo:id/edit",
            class_name="android.widget.EditText",
            editable=True,
            enabled=True,
            focused=True,
        )
    )
    real.display = Mock(return_value=rig.state.page.display)

    def shell(*args, operation):
        if operation == "restore_ime":
            raise PhoneError("ADB_TIMEOUT", "restore timeout")
        return {
            "read_ime": "demo/.OldIme",
            "list_imes": IME,
            "enabled_imes": IME,
            "ime_ready": f"mCurId={IME} mBoundToMethod=true",
            "commit_text": "Broadcast completed: result=-1",
        }.get(operation, "")

    real.shell = Mock(side_effect=shell)
    rig.device.input_text.side_effect = real.input_text
    res = rig.phone.input_text("字", timeout=0.1, operation_id="ime")
    assert any(c.kwargs["operation"] == "commit_text" for c in real.shell.call_args_list)
    assert res["executed"] is True and rig.phone.get_operation("ime")["executed"] is True


def test_duplicate_params_must_not_drop_idempotency(rig):
    line = (
        '{"action":"tap","params":{"x":6,"y":8,"operation_id":"same","expect":{"package":"demo"}},'
        '"params":{"x":6,"y":8,"expect":{"package":"demo"}}}'
    )
    session = cli.Session(persistent=True)
    session.current = rig.phone
    replies = [session.handle(line) for _ in range(2)]
    assert rig.device.tap.call_count == 0 and all(not r["ok"] for r in replies)


def test_invalid_unicode_cannot_terminate_jsonl_after_dispatch(rig):
    line = rb'{"request_id":"\uD800","action":"tap","params":{"x":6,"y":8,"operation_id":"check","expect":{"package":"demo"}}}'
    data = line + b'\n{"request_id":"next","action":"unknown"}\n'
    stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
    buf = io.BytesIO()
    stdout = io.TextIOWrapper(buf, encoding="utf-8")
    with (
        patch.object(cli, "connect_device", return_value=rig.phone),
        patch.object(sys, "stdin", stdin),
        patch.object(sys, "stdout", stdout),
    ):
        cli.main(["--serve"])
    rows = [json.loads(row) for row in buf.getvalue().splitlines()]
    assert len(rows) == 2 and rows[1]["request_id"] == "next"
    rig.device.tap.assert_not_called()
