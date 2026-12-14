"""Reference addressing, compact navigation and delta reconstruction."""
import json
from dataclasses import replace

import pytest
from conftest import native, page
from jsonschema import Draft202012Validator

from phone_automation import apply_delta
from phone_automation.actions import Phone
from phone_automation.cli import Session
from phone_automation.contract import schema
from phone_automation.errors import PhoneError

GO = native("Go", resource_id="demo:id/go", class_name="android.widget.Button",
            clickable=True, enabled=True)
LABEL = native("Before", bounds=(10, 61, 80, 90))
EDIT = native("abc", bounds=(10, 100, 80, 130), resource_id="demo:id/edit", enabled=True,
              class_name="android.widget.EditText", editable=True, focused=True)


def ref(obs, index=0):
    return {"snapshot": obs["snapshot"], "ref": obs["elements"][index]["ref"]}


def merge(obs, delta):
    assert obs["snapshot"] == delta["base"]
    result = {e["ref"]: e for e in obs["elements"]}
    for removed in delta["removed"]:
        del result[removed]
    for row in delta["changed"]:
        result[row["ref"]] = row
    return list(result.values())


def test_jsonl_round_trip_refreshes_refs_without_relocating_or_reobserving(rig):
    rig.state.page = page(GO, LABEL)
    session = Session(persistent=True)
    session.current = rig.phone
    first = session.handle('{"action":"observe"}')["result"]
    assert first["elements"][0]["role"] == "Button"
    assert first["elements"][0]["text"] == "Go"
    assert "bounds" not in first["elements"][0]
    rig.device.tap.side_effect = lambda *_: setattr(rig.state, "page", page(GO, replace(LABEL, text="Done")))
    req = {"action": "tap", "params": {**ref(first), "response": "delta",
           "expect": {"element": {"text": "Done"}}, "operation_id": "try-1"}}
    result = session.handle(json.dumps(req))["result"]
    assert result["status"] == "verified"
    assert set(result["before"]) == {"fingerprint"}
    assert result["after"]["changed"] == [{"ref": "e2", "text": "Done"}]
    assert "elements" not in result["after"]
    assert merge(first, result["after"])[1]["text"] == "Done"
    assert rig.ui.read.call_count == 3  # initial observation, one fresh guard, one verification
    rig.ui.candidates.assert_not_called()
    rig.device.screen.assert_not_called()
    rig.ocr.recognize.assert_not_called()
    replay = session.handle(json.dumps(req))["result"]
    assert replay["trace_id"] == result["trace_id"] and replay["replayed"]
    assert replay["after"] is None
    assert rig.phone.tap(**ref(first))["error"]["code"] == "STALE_SNAPSHOT"
    rig.device.tap.assert_called_once_with(40, 25)
    again = rig.phone.tap(snapshot=result["after"]["snapshot"], ref="e1", expect={"package": "demo"})
    assert again["success"] and again["after"]["elements"][1]["text"] == "Done"


def test_deltas_encode_insertion_removal_and_unchanged_rows(rig):
    rig.state.page = page(GO, LABEL)
    initial = rig.phone.observe()
    rig.state.page = page(GO)
    delta = rig.phone.observe(format="delta", since=initial["snapshot"])
    assert delta["removed"] == ["e2"] and delta["changed"] == []
    assert merge(initial, delta) == initial["elements"][:1]
    reduced = apply_delta(initial, delta)
    assert reduced["elements"] == initial["elements"][:1] and len(initial["elements"]) == 2
    rig.state.page = page(GO, EDIT)
    more = rig.phone.observe(format="delta", since=delta["snapshot"])
    assert more["changed"][0]["editable"] and not more["removed"]
    assert apply_delta(reduced, more)["elements"][1]["editable"]
    with pytest.raises(PhoneError):
        apply_delta(initial, more)
    equal = rig.phone.observe(format="delta", since=more["snapshot"])
    assert not equal["changed"] and not equal["removed"]
    with pytest.raises(PhoneError) as failure:
        rig.phone.observe(format="delta", since=initial["snapshot"])
    assert failure.value.code == "STALE_SNAPSHOT"


@pytest.mark.parametrize("cause", ["other_session", "closed", "reconnect", "moved", "new_window",
                                    "another_user", "rebound_title", "disabled", "other_action"])
def test_stale_references_never_dispatch(rig, cause):
    rig.device.connection_epoch = 0
    rig.state.page = page(GO, LABEL)
    saved = rig.phone.observe()
    phone = rig.phone
    if cause == "other_session":
        phone = Phone(rig.sense)
    elif cause == "closed":
        phone.close()
    elif cause == "reconnect":
        rig.device.connection_epoch += 1
    elif cause == "moved":
        rig.state.page = page(replace(GO, bounds=(1, 2, 3, 4)), LABEL)
    elif cause == "new_window":
        rig.state.page.display = replace(rig.state.page.display, focused_window="demo/.Dialog")
    elif cause == "another_user":
        rig.state.page.display = replace(rig.state.page.display, user_id=10)
    elif cause == "rebound_title":
        rig.state.page = page(GO, replace(LABEL, text="Another recipient"))
    elif cause == "disabled":
        rig.state.page = page(replace(GO, enabled=False), LABEL)
    else:
        assert phone.press_key("BACK", expect={"package": "demo"})["success"]
    result = phone.tap(**ref(saved))
    assert result["error"]["code"] == "STALE_SNAPSHOT" and result["executed"] is False
    rig.device.tap.assert_not_called()


def test_foreign_clock_changes_do_not_stale_a_reference_but_overlay_does(rig):
    clock = replace(LABEL, package="systemui", text="11:59")
    rig.state.page = page(GO, clock)
    saved = rig.phone.observe()
    assert len(saved["elements"]) == 1
    rig.state.page = page(GO, replace(clock, text="12:00"))
    result = rig.phone.tap(**ref(saved), expect={"package": "demo"})
    assert result["success"]
    rig.state.page = page(GO, replace(clock, bounds=GO.bounds))
    covered = rig.phone.tap(**ref(result["after"]), expect={"package": "demo"})
    assert covered["error"]["code"] == "PAGE_CHANGED" and not covered["executed"]
    rig.device.tap.assert_called_once()


def test_ref_editor_rechecks_identity_and_masks_sensitive_fields(rig):
    rig.state.page = page(EDIT)
    saved = rig.phone.observe()
    rig.device.set_text.side_effect = lambda *_a, **_kw: setattr(rig.state, "page", page(replace(EDIT, text="新")))
    result = rig.phone.set_text("新", **ref(saved), response="delta")
    assert result["text_verification"]["matched"] and result["success"]
    # Replacing one of one rows is smaller than sending a delta envelope.
    assert "elements" in result["after"]
    assert apply_delta(saved, result["after"])["elements"][0]["text"] == "新"
    rig.state.page = page(replace(EDIT, password=True, text="hidden"))
    masked = rig.phone.observe()
    assert "hidden" not in json.dumps(masked)
    refused = rig.phone.input_text("q", **ref(masked), expect={"editor": {"text": "hiddenq"}})
    assert refused["executed"] is False and not refused["success"]
    rig.device.bound_editor.assert_not_called()


def test_ref_checked_noop_and_invalid_ref(rig):
    toggle = replace(GO, checkable=True, checked=True)
    rig.state.page = page(toggle)
    saved = rig.phone.observe()
    result = rig.phone.set_checked(**ref(saved), checked=True)
    assert result["success"] and not result["executed"]
    bad = rig.phone.tap(snapshot=result["after"]["snapshot"], ref="e42")
    assert bad["error"]["code"] == "INVALID_REFERENCE" and not bad["executed"]
    rig.device.tap.assert_not_called()
    rig.device.click_if_checked.assert_not_called()


def test_emoji_verified_by_native_value_preserves_xml_guard_on_next_ref(rig):
    rig.state.page = page(GO, EDIT)
    rig.device.set_text.side_effect = lambda *_a, **_kw: setattr(rig.state, "page", page(GO, replace(EDIT, text="..")))
    rig.device.editor_text.return_value = "🧪"
    initial = rig.phone.observe()
    result = rig.phone.set_text("🧪", **ref(initial, 1), response="delta")
    assert result["success"]
    current = apply_delta(initial, result["after"])
    assert current["elements"][1]["text"] == "🧪"
    assert rig.phone.tap(**ref(current), expect={"package": "demo"})["success"]
    rig.device.tap.assert_called_once()


@pytest.mark.parametrize("action,params", [
    ("observe", {"format": "delta"}), ("observe", {"since": "0"*24}),
    ("tap", {"ref": "e1"}), ("tap", {"snapshot": "0"*24}),
    ("tap", {"ref": "e1", "snapshot": "0"*24, "selector": {"text": "Go"}}),
    ("tap", {"ref": "e1", "snapshot": "0"*24, "x": 1, "y": 2}),
    ("tap", {"x": 1, "y": 1, "response": "delta"}),
    ("tap", {"x": 1, "y": 1, "operation_id": ""}),
    ("scroll", {"direction": "down", "snapshot": "0"*24}),
    ("set_text", {"text": "abc", "ref": "e0", "snapshot": "0"*24}),
    ("input_text", {"text": "abc", "expect": {"editor": {"selection_start": 0, "selection_end": 0}}}),
])
def test_reference_contract_is_unambiguous(action, params):
    request = {"action": action, "params": params}
    assert not Draft202012Validator(schema()).is_valid(request)
    response = Session().handle(json.dumps(request))
    assert response["error"]["code"] == "INVALID_ARGUMENT"
