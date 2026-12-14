"""Invariants that depend on Android instance IDs, not label or layout changes."""
import io
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import native, page

from phone_automation import PhoneError, apply_delta, cli
from phone_automation.adb import Device
from phone_automation.models import Display


def window():
    item = native("Go", enabled=True, clickable=True, class_name="android.widget.Button", resource_id="button")
    screen = page(item)
    screen.display = replace(screen.display, focused_window="demo/.Main", user_id=0,
                             window_id="abcd", activity_id="ef12")
    return screen


@pytest.mark.parametrize("change", [{"window_id": "f00"}, {"activity_id": "ba9"}, {"window_id": None}])
@pytest.mark.parametrize("operation", ["tap", "capture", "set_checked", "set_text", "input_text",
                                        "editor_action", "scroll"])
def test_replaced_instance_refused_before_any_effect_even_without_conditional_shell(rig, operation, change):
    original = window()
    rig.state.page = original
    initial = rig.phone.observe(require_window=True)
    assert initial["window_identity"]
    new = replace(original, display=replace(original.display, **change))
    assert original.fingerprint == new.fingerprint
    rig.state.page = new
    args = {"ref": initial["elements"][0]["ref"], "snapshot": initial["snapshot"], "timeout": 0.1}
    commands = {
        "tap": ("tap", {}), "capture": ("tap", {"capture": True}),
        "set_checked": ("set_checked", {"checked": True}), "set_text": ("set_text", {"text": "a"}),
        "input_text": ("input_text", {"text": "b"}), "editor_action": ("editor_action", {"action": "send"}),
        "scroll": ("scroll", {"direction": "down"}),
    }
    action, extra = commands[operation]
    result = rig.phone.execute_action(action, **args, **extra)
    assert result["executed"] is False and result["error"]["code"] == "STALE_SNAPSHOT"
    assert result["steps"] == [] and not rig.device.method_calls


def test_adb_tokens_are_available_without_fast_transport(monkeypatch):
    monkeypatch.setenv("PHONE_AUTOMATION_SHELL_TRANSPORT", "cli")
    device = Device(Mock(), "test")
    dump = ("Display: mDisplayId=0\n init=100x200 cur=100x200\n"
            "mCurrentFocus=Window{abcd u0 demo/.Main}\n"
            "mFocusedApp=ActivityRecord{ef12 u0 demo/.Main t54}")
    device.shell = Mock(return_value=dump)
    before = device.display()
    assert device.window_guard is None
    assert before == Display("demo", "demo.Main", (100, 200), "demo/.Main", 0, "abcd", "ef12")
    device.shell.return_value = dump.replace("ef12", "aa23")
    assert device.display() != before


def test_strict_observation_never_issues_unidentified_reference(rig):
    rig.state.page = page(native("Go"))
    assert rig.phone.observe()["window_identity"] is False
    with pytest.raises(PhoneError) as exc:
        rig.phone.observe(require_window=True)
    assert exc.value.code == "WINDOW_IDENTITY_UNAVAILABLE"
    assert rig.phone.runtime.snapshots.latest is None


def test_stale_image_and_handle_are_refused_after_relaunch(rig):
    rig.state.page = window()
    frame = rig.phone.get_screen(preview=False)
    handle = rig.phone.find_element(text="Go")
    rig.state.page = replace(rig.state.page, display=replace(rig.state.page.display, window_id="123"))
    for result in (rig.phone.tap(10, 20, frame=frame["frame"]), handle.click()):
        assert result["error"]["code"] == "PAGE_CHANGED" and not result["executed"]
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("expected", [{"attributes": {"selector": {"text": "foreign"}, "values": {"checked": True}}},
                                      {"count": {"selector": {"text": "foreign"}, "equals": 1}},
                                      {"count": {"selector": {"text": "foreign"}, "equals": 0}}])
def test_foreign_window_descendant_does_not_constitute_evidence(rig, expected):
    root = replace(native("top"), package="other")
    rig.state.page = page(root, native("foreign", ancestors=(0,), checked=True))
    result = rig.phone.press_key("BACK", expect=expected, timeout=.1)
    assert not result["success"] and result["error"]["code"] == "POSTCONDITION_TIMEOUT"


@pytest.mark.parametrize("change", [{"user_id": 10}, {"connection_epoch": 1}])
def test_wake_confirmation_cannot_cross_accounts_or_connections(rig, change):
    before = {"user_id": 0, "awake": False, "connection_epoch": 0}
    rig.device.health.side_effect = [before, {**before, "awake": True, **change}]
    result = rig.phone.press_key("WAKEUP", operation_id="wake")
    assert result["executed"] and result["status"] == "unverified"
    assert rig.phone.get_operation("wake")["status"] == "unverified"
    rig.device.key.assert_called_once_with("WAKEUP")


def test_other_description_cannot_confirm_exact_text_even_when_value_matches(rig):
    a = native("old", class_name="android.widget.EditText", resource_id="id", editable=True, description="A")
    rig.state.page = page(a)
    rig.device.set_text.side_effect = lambda *_a, **_kw: setattr(
        rig.state, "page", page(replace(a, text="new", description="B")))
    result = rig.phone.set_text("new", selector={"description": "A"}, timeout=.1)
    assert result["executed"] and result["error"]["code"] == "TEXT_NOT_VERIFIED"


def test_delta_after_malformed_driver_text_keeps_receipt(rig, monkeypatch):
    rig.state.page = window()
    first = rig.phone.observe()
    updated = replace(rig.state.page, elements=[native("\ud800")])
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", updated)
    session = cli.Session(persistent=True)
    session.current = rig.phone
    response = session.handle(json.dumps({"action": "tap", "params": {"snapshot": first["snapshot"],
        "ref": "e1", "response": "delta", "operation_id": "test", "expect": {"package": "demo"}}}))
    output = io.StringIO()
    monkeypatch.setattr("sys.stdout", output)
    cli._emit(response)
    wire = json.loads(output.getvalue().encode("utf-8"))
    assert wire["result"]["executed"] and wire["trace_id"] == rig.phone.get_operation("test")["trace_id"]
    assert apply_delta(first, wire["result"]["after"])["elements"][0]["text"] == "�"


def test_refreshed_list_insert_falls_back_to_full_page(rig):
    rows = [native("Row " + str(i), resource_id=f"row{i}") for i in range(50)]
    rig.state.page = page(*rows)
    first = rig.phone.observe()
    rig.state.page = page(native("Added"), *rows)
    next_page = rig.phone.observe(format="delta", since=first["snapshot"])
    assert "elements" in next_page and "base" not in next_page
    assert apply_delta(first, next_page)["elements"][0]["text"] == "Added"


def test_scoped_action_keeps_track_of_editor_replaced_with_another_description(rig):
    from contextlib import nullcontext

    card = native(resource_id="card")
    editor = native("old", resource_id="edit", editable=True, focused=True, enabled=True,
                    class_name="android.widget.EditText", description="first", ancestors=(0,))
    rig.state.page = page(card, editor)
    binding = Mock()
    rebound = page(card, replace(editor, description="other"), native("Done", bounds=(1, 80, 75, 100)))
    binding.commit.side_effect = lambda **_: setattr(rig.state, "page", rebound)
    rig.device.bound_editor.side_effect = lambda _: nullcontext(binding)
    result = rig.phone.editor_action("search", selector={"resource_id": "edit", "within": {"resource_id": "card"}},
                                     expect={"element": {"text": "Done"}}, timeout=.1)
    assert result["executed"] and result["error"]["code"] == "EDITOR_IDENTITY_UNCONFIRMED"
    binding.commit.assert_called_once()
