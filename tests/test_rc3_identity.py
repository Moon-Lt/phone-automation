from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page, screen

from phone_automation.models import Element

FIELD = native(
    "draft",
    resource_id="edit",
    class_name="android.widget.EditText",
    enabled=True,
    editable=True,
    focused=False,
    ancestors=(0,),
)
OWNER = native("Recipient A", resource_id="card", bounds=(0, 0, 100, 120))
OTHER = replace(OWNER, text="Recipient B")
EXPECT = {"package": "demo"}


def bind(rig):
    binding = Mock()
    rig.device.bound_editor.side_effect = lambda e: nullcontext(binding)
    return binding


def test_snapshot_card_swapped_on_focus(rig):
    rig.state.page = page(OWNER, FIELD)
    saved = rig.phone.observe()
    rig.device.tap.side_effect = lambda *_: setattr(
        rig.state, "page", page(OTHER, replace(FIELD, focused=True))
    )
    binding = bind(rig)
    result = rig.phone.editor_action("send", ref="e2", snapshot=saved["snapshot"], timeout=0.1, expect=EXPECT)
    assert not binding.commit.called, (result["status"], binding.commit.call_args, result["steps"])


def test_snapshot_card_replaced_before_readback(rig):
    rig.state.page = page(OWNER, FIELD)
    saved = rig.phone.observe()
    rig.device.set_text.side_effect = lambda *_, **kw: setattr(
        rig.state, "page", page(OTHER, replace(FIELD, text="new"))
    )
    result = rig.phone.set_text("new", ref="e2", snapshot=saved["snapshot"], timeout=0.1)
    assert not result["success"], (result["status"], result["text_verification"], result["after"])


@pytest.mark.parametrize("stage", ["focus", "ticket"])
def test_corrected_ref_lost_during_focus_or_ticket(rig, stage):
    rig.state.page = page(OWNER, FIELD)
    raw = replace(FIELD, text="..", focused=(stage == "ticket"))
    rig.device.set_text.side_effect = lambda *_, **kw: setattr(rig.state, "page", page(OWNER, raw))
    rig.device.editor_text.return_value = "🧪"
    write = rig.phone.set_text("🧪", selector={"resource_id": "edit"}, response="compact", timeout=0.1)
    assert write["success"]
    saved = write["after"]
    assert saved["elements"][1]["text"] == "🧪"
    binding = Mock()

    def change(*_):
        rig.device.editor_text.return_value = "🚲"
        rig.state.page = page(OWNER, replace(raw, focused=True))
        return nullcontext(binding)

    rig.device.tap.side_effect = change
    rig.device.bound_editor.side_effect = change if stage == "ticket" else (lambda e: nullcontext(binding))
    result = rig.phone.editor_action("send", ref="e2", snapshot=saved["snapshot"], timeout=0.1, expect=EXPECT)
    assert not binding.commit.called, (
        result["status"],
        binding.commit.call_args,
        rig.device.editor_text.call_count,
    )


def test_popup_hidden_editor(rig):
    base = replace(page().display, focused_window="demo/.Main", window_id="abc", user_id=0, activity_id="ef")
    rig.state.page = replace(page(OWNER, FIELD), display=base)
    root = native("", bounds=(0, 0, 65, 80))
    panel = native("", resource_id="android:id/suggestionWindowContainer", ancestors=(0,))
    word = native("", resource_id="android:id/deleteButton", ancestors=(0, 1))
    unknown = replace(FIELD, bounds=None)
    popup = replace(
        page(root, panel, word, unknown),
        display=replace(base, focused_window="PopupWindow:123", window_id="xyz"),
    )
    rig.device.set_text.side_effect = lambda *_, **kw: setattr(rig.state, "page", popup)

    def dismiss(*_, **kw):
        rig.state.page = replace(page(OWNER, replace(FIELD, text="new")), display=base)
        return "DISMISSED"

    rig.device.shell.side_effect = dismiss
    result = rig.phone.set_text(
        "new", selector={"resource_id": "edit"}, recover_editor_popup=True, timeout=0.1
    )
    assert not rig.device.shell.called, (result["status"], result["steps"])


def test_scoped_swipe_over_sibling_window(rig):
    root = native(bounds=(0, 0, 100, 200), resource_id="root")
    container = native(bounds=(5, 15, 90, 170), resource_id="list", ancestors=(0,), enabled=True)
    overlay = native("Another window", bounds=(0, 40, 100, 199))
    rig.state.page = page(root, container, overlay)
    result = rig.phone.scroll_to(
        {"resource_id": "item"}, container={"resource_id": "list"}, max_swipes=1, timeout=0.3
    )
    assert not rig.device.swipe.called, (result["status"], result["steps"])


def test_compound_visual_never_coincides_with_editor_value(rig):
    rig.state.page = page(OWNER, FIELD)
    raw = replace(FIELD, text="..")
    rig.device.set_text.side_effect = lambda *_, **kw: setattr(rig.state, "page", page(OWNER, raw))
    rig.state.editor = "🧪"
    rig.state.picture = screen("black")
    done = screen()
    old = screen("black")

    def capture():
        if rig.device.screen.call_count == 1:
            rig.state.editor = "🚲"
            rig.state.picture = done
        return rig.state.picture

    def read(*_):
        if rig.device.editor_text.call_count == 2:
            rig.state.picture = old
            rig.state.editor = "🧪"
        return rig.state.editor

    rig.device.screen.side_effect = capture
    rig.device.editor_text.side_effect = read
    rig.ocr.recognize.side_effect = lambda frame, region: (
        [Element("ocr", (10, 146, 60, 170), text="Done")] if frame is done else []
    )
    result = rig.phone.set_text(
        "🧪", selector={"resource_id": "edit"}, expect={"element": {"text": "Done"}}, timeout=0.2
    )
    assert not result["success"], (
        result["status"],
        rig.device.editor_text.call_count,
        rig.device.screen.call_count,
        result["postcondition"],
    )
