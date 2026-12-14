"""Regression cases found by the RC2 review. All devices and effects are simulated."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page

from phone_automation.adb import Device


def test_scoped_handle_keeps_its_original_hint(rig):
    card = native(resource_id="card", bounds=(0, 0, 100, 90))
    button = native(
        "Save", resource_id="action", class_name="Button", ancestors=(0,), enabled=True, clickable=True
    )
    rig.state.page = page(card, button)
    handle = rig.phone.find_element(hint="Save", within={"resource_id": "card"})
    assert handle.element.text == "Save"

    # The card reuses its action slot for a different operation.
    rig.state.page = page(card, replace(button, text="Delete"))
    result = handle.click(expect={"package": "demo"}, timeout=0.1)
    assert not rig.device.tap.called, (rig.device.tap.call_args, result["target"], result["status"])


def test_explicit_parent_tap_avoids_separate_clickable_child(rig):
    card = native("Open", resource_id="card", bounds=(0, 0, 100, 100), clickable=True, enabled=True)
    child = native(
        "Remove",
        resource_id="remove",
        bounds=(30, 30, 70, 70),
        clickable=True,
        enabled=True,
        ancestors=(0,),
    )
    rig.state.page = page(card, child)
    result = rig.phone.tap(selector={"resource_id": "card"}, expect={"package": "demo"}, timeout=0.1)
    if rig.device.tap.called:
        x, y = rig.device.tap.call_args.args
        assert not (30 <= x < 70 and 30 <= y < 70), (x, y, result["status"])


def test_disappeared_editor_cannot_use_unchanged_peer_to_confirm_write(rig):
    original = native(
        "old", resource_id="edit", class_name="android.widget.EditText", editable=True, enabled=True
    )
    other = replace(original, text="new", bounds=(5, 110, 75, 140))
    rig.state.page = page(original, other)

    def accepted_then_removed(editor, value, display, **options):
        assert editor == original and options["match_text"] == "old"
        # The requested field disappears. The unrelated field never changed.
        rig.state.page = page(other)

    rig.device.set_text.side_effect = accepted_then_removed
    result = rig.phone.set_text("new", selector={"text": "old"}, timeout=0.1)
    assert result["executed"] is True
    assert result["success"] is not True, (
        result["status"],
        result["evidence"],
        result["text_verification"],
    )


def test_focus_drift_during_unicode_keyboard_setup_blocks_broadcast(rig):
    first = native(
        "draft",
        resource_id="first",
        class_name="android.widget.EditText",
        editable=True,
        enabled=True,
        focused=True,
    )
    second = replace(first, resource_id="second", text="", focused=False, bounds=(5, 110, 75, 140))
    initial = page(first, second)
    initial.display = replace(initial.display, user_id=0, window_id="w123", activity_id="a123")
    rig.state.page = initial
    device = Device(Mock(), "offline")
    device.display = lambda: rig.state.page.display
    device._keyboard_broadcast = Mock()

    @contextmanager
    def switch_keyboard(expected):
        rig.state.page = replace(
            initial, elements=[replace(first, focused=False), replace(second, focused=True)]
        )
        yield "0"

    device._bound_keyboard = switch_keyboard
    rig.device.input_text.side_effect = device.input_text
    result = rig.phone.input_text("字", timeout=0.1)
    assert not device._keyboard_broadcast.called, (
        device._keyboard_broadcast.call_args,
        result["executed"],
        result["status"],
    )


@pytest.mark.parametrize("action", ["input_text", "editor_action"])
def test_focus_tap_cannot_rebind_snapshot_to_different_editor(rig, action):
    first = native(
        "draft A",
        resource_id="edit",
        class_name="android.widget.EditText",
        editable=True,
        enabled=True,
        focused=False,
    )
    second = replace(
        first, text="draft B", description="Recipient B", bounds=(5, 110, 75, 140), focused=True
    )
    initial = page(first)
    initial.display = replace(initial.display, user_id=0, window_id="w123", activity_id="a123")
    rig.state.page = initial
    saved = rig.phone.observe(require_window=True)
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", replace(initial, elements=[second]))
    binding = Mock()
    binding.user = "0"
    rig.device.bound_editor.side_effect = lambda editor: nullcontext(binding)

    def commit(**params):
        updated = replace(second, text=second.text + params.get("text", ""))
        rig.state.page = replace(initial, elements=[updated])

    binding.commit.side_effect = commit
    options = {
        "snapshot": saved["snapshot"], "ref": saved["elements"][0]["ref"],
        "expect": {"package": "demo"}, "timeout": 0.1,
    }
    if action == "input_text":
        result = rig.phone.input_text("!", **options)
    else:
        result = rig.phone.editor_action("send", **options)
    assert not binding.commit.called, (
        rig.device.bound_editor.call_args.args[0].description,
        binding.commit.call_args,
        result["status"],
    )


@pytest.mark.parametrize("extra", [{}, {"expect": {"package": "demo"}}], ids=["direct", "with_expect"])
@pytest.mark.parametrize("case", ["unrelated_root", "covered"])
def test_scroll_requires_an_uncovered_descendant_in_the_requested_list(rig, case, extra):
    root = native(resource_id="root", bounds=(0, 0, 100, 200))
    container = native(
        resource_id="list", bounds=(0, 0, 100, 180), ancestors=(0,), enabled=True, scrollable=True
    )
    row = native("Result", resource_id="result", bounds=(5, 110, 75, 140), ancestors=(0, 1))
    if case == "unrelated_root":
        # Same package, different window root, overlapping the requested list.
        rig.state.page = page(root, container, replace(row, ancestors=()))
    else:
        keyboard = replace(native("Keyboard", bounds=(0, 100, 100, 200)), package="keyboard")
        rig.state.page = page(root, container, row, keyboard)
    result = rig.phone.scroll_to(
        {"resource_id": "result"}, container={"resource_id": "list"}, max_swipes=0, timeout=0.1, **extra
    )
    assert result["success"] is not True, (result["evidence"], result["target"])


def test_native_get_text_and_expected_element_must_coexist(rig):
    editor = native(
        "old", resource_id="edit", class_name="android.widget.EditText", editable=True, enabled=True
    )
    pending = native("Pending", resource_id="pending", bounds=(5, 110, 75, 140))
    rig.state.page = page(editor, pending)

    def get_text(current):
        # The delayed update lands between dumpWindowHierarchy and getText.
        # At no time were the new text and the pending indicator present together.
        rig.state.page = page(replace(editor, text=".."))
        return "\U0001f9ea"

    rig.device.editor_text.side_effect = get_text
    result = rig.phone.set_text(
        "\U0001f9ea",
        selector={"resource_id": "edit"},
        expect={"element": {"resource_id": "pending"}},
        timeout=0.1,
    )
    assert result["executed"] is True
    assert not result["success"], (
        result["status"],
        result["text_verification"],
        [e["text"] for e in result["after"]["elements"]],
    )


def test_corrected_snapshot_ref_detects_changed_native_text_behind_same_xml(rig):
    editor = native(
        "old", resource_id="edit", class_name="android.widget.EditText", editable=True, enabled=True
    )
    send = native("Send", resource_id="send", bounds=(5, 110, 75, 140), clickable=True, enabled=True)
    rig.state.page = page(editor, send)
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(
        rig.state, "page", page(replace(editor, text=".."), send)
    )
    rig.device.editor_text.return_value = "\U0001f9ea"
    write = rig.phone.set_text(
        "\U0001f9ea", selector={"resource_id": "edit"}, response="compact", timeout=0.1
    )
    saved = write["after"]
    assert write["success"] and saved["elements"][0]["text"] == "\U0001f9ea"
    # A different supplementary character has the same lossy XML representation.
    rig.device.editor_text.return_value = "\U0001f6b2"
    result = rig.phone.tap(
        snapshot=saved["snapshot"], ref=saved["elements"][1]["ref"], expect={"package": "demo"}, timeout=0.1
    )
    assert not rig.device.tap.called, (
        rig.device.tap.call_args,
        result["status"],
        rig.device.editor_text.call_count,
    )
