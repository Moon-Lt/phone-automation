import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from phone_automation.cli import Session
from phone_automation.errors import PhoneError

from conftest import native, page


def test_expect_attributes_verifies_checked_state(rig):
    toggle = native("On", resource_id="demo:id/toggle", class_name="android.widget.Switch",
                    checked=True, enabled=True)
    rig.state.page = page(toggle)
    result = rig.phone.tap(selector={"resource_id": toggle.resource_id},
                           expect={"attributes": {"selector": {"resource_id": toggle.resource_id},
                                                   "values": {"checked": True}}})
    assert result["success"] is True
    assert result["postcondition"]["attributes"] == {"checked": True}


def test_expect_attributes_rejects_wrong_state_without_repeating_tap(rig):
    toggle = native("Off", resource_id="demo:id/toggle", class_name="android.widget.Switch",
                    checked=False, enabled=True)
    rig.state.page = page(toggle)
    result = rig.phone.tap(selector={"resource_id": toggle.resource_id},
                           expect={"attributes": {"selector": {"resource_id": toggle.resource_id},
                                                   "values": {"checked": True}}},
                           timeout=.1)
    assert result["success"] is False
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    rig.device.tap.assert_called_once()


def test_expect_count_scopes_to_visible_native_matches(rig):
    rows = [native(f"Row {i}", resource_id="demo:id/row", bounds=(5, 10 + i * 30, 75, 35 + i * 30))
            for i in range(3)]
    add = native("Add", resource_id="demo:id/add", clickable=True)
    rig.state.page = page(add, *rows)
    result = rig.phone.tap(selector={"resource_id": add.resource_id},
                           expect={"count": {"selector": {"resource_id": "demo:id/row"}, "equals": 3}})
    assert result["success"] is True
    assert result["postcondition"]["count"]["observed"] == 3


def test_count_schema_rejects_unbounded_or_missing_equals(rig):
    session = Session()
    session.current = rig.phone
    for expect in (
        {"count": {"selector": {"resource_id": "demo:id/row"}}},
        {"count": {"selector": {"resource_id": "demo:id/row"}, "equals": -1}},
        {"attributes": {"selector": {"resource_id": "demo:id/toggle"}, "values": {"checked": "true"}}},
        {"count": {"selector": {"hint": "an icon"}, "equals": 0}},
        {"attributes": {"selector": {"hint": "the switch"}, "values": {"checked": True}}},
        {"editor": {"selection_start": 1}},
        {"editor": {"selection_end": 1}},
    ):
        reply = session.handle(json.dumps({"action": "tap", "params": {
            "selector": {"resource_id": "demo:id/add"}, "expect": expect}}))
        assert reply["error"]["code"] == "INVALID_ARGUMENT"
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("nodes", [
    [],
    [replace(native("Notification"), package="systemui")],
    [native("Unrelated")],
    [native(resource_id="panel"), native(resource_id="panel")],
    [native(resource_id="panel", visible=False), native("Unrelated")],
])
def test_zero_scoped_count_requires_an_identifiable_container(rig, nodes):
    rig.state.page = page(*nodes)
    end = {"count": {"selector": {"resource_id": "row", "within": {"resource_id": "panel"}}, "equals": 0}}
    result = rig.phone.tap(x=1, y=1, expect=end, timeout=.1)
    assert not result["success"] and result["executed"]
    assert result["postcondition"]["count"]["observed"] is None
    rig.device.tap.assert_called_once()


@pytest.mark.parametrize("nodes", [[], [replace(native("Notification"), package="systemui")]])
def test_zero_unscoped_count_requires_a_foreground_tree(rig, nodes):
    rig.state.page = page(*nodes)
    result = rig.phone.tap(x=1, y=1, expect={"count":{"selector":{"resource_id":"row"}, "equals":0}}, timeout=.1)
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert result["postcondition"]["count"]["observed"] is None


def test_count_excludes_hidden_foreign_and_outside_rows(rig):
    panel = native(resource_id="panel")
    row = native(resource_id="row", ancestors=(0,))
    foreign = replace(row, package="systemui")
    rig.state.page = page(panel, row, foreign, replace(row, visible=False), replace(row, ancestors=()))
    end = {"count":{"selector":{"resource_id":"row", "within":{"resource_id":"panel"}}, "equals":1}}
    assert rig.phone.tap(x=1, y=1, expect=end)["success"]
    rig.state.page = page(panel, foreign, replace(row, ancestors=()))
    end["count"]["equals"] = 0
    result = rig.phone.tap(x=1, y=1, expect=end)
    assert result["success"] and result["postcondition"]["count"]["observed"] == 0


def test_foreign_title_cannot_establish_count_scope(rig):
    rig.state.page = page(native(resource_id="panel"), replace(native("A", ancestors=(0,)), package="systemui"))
    selector = {"resource_id":"row", "within":{"resource_id":"panel", "contains_text":"A"}}
    result = rig.phone.tap(x=1, y=1, expect={"count":{"selector":selector, "equals":0}}, timeout=.1)
    assert result["postcondition"]["count"]["observed"] is None and result["success"] is False


def test_attribute_and_count_checked_after_native_wait(rig):
    toggle = native(resource_id="toggle", checked=True)
    row = native(resource_id="row")
    rig.state.page = page(toggle, row, native("Dialog"))
    def close_dialog(selector, seconds, *, gone=False):
        rig.state.page = page(replace(toggle, checked=False))
        return True
    rig.ui.wait_native.side_effect = close_dialog
    end = {"gone":{"text":"Dialog"},
           "attributes":{"selector":{"resource_id":"toggle"}, "values":{"checked":True}},
           "count":{"selector":{"resource_id":"row"},"equals":1}}
    result = rig.phone.tap(x=1, y=1, expect=end, timeout=.1)
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert result["postcondition"]["count"]["observed"] == 0
    assert result["postcondition"]["attributes"] == {"checked":False}
    rig.device.tap.assert_called_once()


def test_attributes_handle_unknown_ambiguous_and_foreign_nodes(rig):
    selector = {"resource_id":"toggle"}
    toggle = native(resource_id="toggle", checked=False)
    end = {"attributes":{"selector":selector, "values":{"checked":False}}}
    for nodes in ([toggle, toggle], [replace(toggle, checked=None)], [replace(toggle, package="systemui")]):
        rig.state.page = page(*nodes)
        assert rig.phone.tap(x=1, y=1, expect=end, timeout=.1)["error"]["code"] == "POSTCONDITION_TIMEOUT"
    rig.state.page = page(toggle, replace(toggle, checked=True, package="systemui"))
    assert rig.phone.tap(x=1, y=1, expect=end)["success"]


def test_editor_expect_text_checks_the_complete_value(rig):
    edit = native("ABCD", resource_id="demo:id/edit", class_name="android.widget.EditText",
                  focused=True, editable=True)
    rig.state.page = page(edit)
    rig.device.bound_editor.side_effect = lambda _: __import__("contextlib").nullcontext(
        type("Binding", (), {"commit": lambda self, **kwargs: setattr(rig.state, "page",
            page(native("X", resource_id="demo:id/edit", class_name="android.widget.EditText",
                        focused=True, editable=True)))})())
    result = rig.phone.input_text(
        "X",
        selector={"resource_id": edit.resource_id},
        expect={"editor": {"text": "ABCDX"}},
        timeout=.1,
    )
    assert result["success"] is False
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"


def test_editor_expect_selection_uses_the_bound_input_connection(rig):
    edit = native("ABCD", resource_id="demo:id/edit", class_name="android.widget.EditText",
                  focused=True, editable=True)
    rig.state.page = page(edit)

    class Binding:
        def commit(self, **kwargs):
            rig.state.page = page(native("ABCDX", resource_id="demo:id/edit",
                                         class_name="android.widget.EditText", focused=True, editable=True))

        def editor_state(self):
            return "ABCDX", 5, 5

    rig.device.bound_editor.side_effect = lambda _: __import__("contextlib").nullcontext(Binding())
    result = rig.phone.input_text(
        "X",
        selector={"resource_id": edit.resource_id},
        expect={"editor": {"text": "ABCDX", "selection_start": 5, "selection_end": 5}},
        timeout=.1,
    )
    assert result["success"] is True
    assert result["text_verification"]["source"] == "bound_input_connection"
    assert result["text_verification"]["observed_selection"] == [5, 5]


@pytest.mark.parametrize(("expectation", "verified"), [
    ({"text": "1234"}, False),
    ({"text": "12-34"}, True),
    ({"text": "12-34", "selection_start": 4, "selection_end": 4}, False),
])
def test_editor_formatted_after_submission(rig, expectation, verified):
    edit = native("", resource_id="demo:id/number", class_name="android.widget.EditText",
                  focused=True, editable=True)
    rig.state.page = page(edit)
    commits = []

    class Binding:
        def commit(self, *, text):
            commits.append(text)
            rig.state.page = page(replace(edit, text=text))

        def editor_state(self):
            return "1234", 4, 4

    @contextmanager
    def bound_editor(_):
        yield Binding()
        rig.state.page = page(replace(edit, text="12-34"))

    rig.device.bound_editor.side_effect = bound_editor
    result = rig.phone.input_text("1234", selector={"resource_id": edit.resource_id},
                                  expect={"editor": expectation}, timeout=.1)
    assert result["success"] is verified
    assert result["text_verification"]["source"] == "ui_hierarchy"
    assert "observed_selection" not in result["text_verification"]
    assert commits == ["1234"]


def test_editor_expect_selection_rejects_wrong_cursor_without_replaying(rig):
    edit = native("ABCD", resource_id="demo:id/edit", class_name="android.widget.EditText",
                  focused=True, editable=True)
    rig.state.page = page(edit)

    class Binding:
        def commit(self, **kwargs):
            rig.state.page = page(native("ABCDX", resource_id="demo:id/edit",
                                         class_name="android.widget.EditText", focused=True, editable=True))

        def editor_state(self):
            return "ABCDX", 5, 5

    rig.device.bound_editor.side_effect = lambda _: __import__("contextlib").nullcontext(Binding())
    result = rig.phone.input_text(
        "X",
        selector={"resource_id": edit.resource_id},
        expect={"editor": {"text": "ABCDX", "selection_start": 0, "selection_end": 0}},
        timeout=.1,
    )
    assert result["success"] is False
    assert result["error"]["code"] == "POSTCONDITION_TIMEOUT"
    assert len([step for step in result["steps"] if step["operation"] == "input_text"]) == 1
