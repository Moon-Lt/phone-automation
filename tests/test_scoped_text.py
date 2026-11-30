from unittest.mock import Mock
from contextlib import nullcontext

import pytest

from phone_automation.adb import Device, EditorScope
from phone_automation.errors import PhoneError
from phone_automation.models import Page, Selector
from phone_automation.uiautomator import parse_hierarchy
from conftest import native, page


SCOPE = {"resource_id": "card", "contains_text": "A"}
QUERY = {"resource_id": "edit", "within": SCOPE}


def cards(labels, *, value="", title_on_card=False, nested_title=False, description="Draft"):
    rows = []
    for i, label in enumerate(labels):
        y = 80 * i
        title = f'<node text="{label}" class="android.widget.TextView" bounds="[0,{y}][45,{y+18}]" package="demo"/>'
        if nested_title:
            title = f'<node class="Header">{title}</node>'
        row_text = label if title_on_card else ""
        rows.append(f'<node text="{row_text}" resource-id="card" bounds="[0,{y}][98,{y+76}]" package="demo">'
                    + ("" if title_on_card else title)
                    + f'<node text="{value}" resource-id="edit" class="android.widget.EditText" enabled="true" '
                      f'content-desc="{description}" package="demo" bounds="[0,{y+20}][98,{y+70}]"/></node>')
    xml = "<hierarchy>" + "".join(rows) + "</hierarchy>"
    return Page(page().display, parse_hierarchy(xml, (100, 200)), xml)


@pytest.mark.parametrize("within,title_on_card,relations", [
    ({"resource_id": "card"}, False, ["child"]),
    (SCOPE, True, ["child"]),
    (SCOPE, False, ["child", "sibling"]),
])
def test_device_reuses_the_complete_native_scope_for_count_write_and_unicode_read(within, title_on_card, relations):
    state = cards(["A"], title_on_card=title_on_card)
    query = Selector(resource_id="edit", within=within)
    editor, = state.native_matches(query)
    scope = EditorScope.from_page(state, editor, query)
    device = Device(Mock(), "test")
    device.display = Mock(return_value=state.display)
    device.rpc_once = Mock(side_effect=[1, True, 1, "新🧪"])
    device.set_text(editor, "新🧪", state.display, scope=scope)
    assert device.editor_text(editor, scope=scope) == "新🧪"
    addresses = [call.args[1][0] for call in device.rpc_once.call_args_list]
    assert all(addr == addresses[0] for addr in addresses)
    address = addresses[0]
    assert address["resourceId"] == "card" and address["childOrSibling"] == relations
    assert address["childOrSiblingSelector"][-1]["resourceId"] == "edit"
    if title_on_card:
        assert address["text"] == "A"
    if relations[-1] == "sibling":
        title = address["childOrSiblingSelector"][0]
        assert title["text"] == "A" and title["className"] == "android.widget.TextView"


def test_nested_title_in_another_branch_fails_before_writing(rig):
    rig.state.page = cards(["A"], nested_title=True)
    result = rig.phone.set_text("new", selector=QUERY)
    assert result["error"]["code"] == "EDITOR_SCOPE_UNSUPPORTED" and result["executed"] is False
    rig.device.set_text.assert_not_called()
    rig.device.tap.assert_not_called()
    rig.device.input_text.assert_not_called()


def test_scoped_native_rejection_never_writes_to_the_unscoped_input_method(rig):
    rig.state.page = cards(["A"])
    rig.device.set_text.side_effect = PhoneError("SET_TEXT_UNSUPPORTED", "declined", dispatched=False)
    result = rig.phone.set_text("new", selector=QUERY)
    assert result["error"]["code"] == "EDITOR_SCOPE_UNSUPPORTED" and result["executed"] is False
    rig.device.set_text.assert_called_once()
    rig.device.input_text.assert_not_called()
    rig.device.tap.assert_not_called()


@pytest.mark.parametrize("after", [cards(["B"], value="new"), cards(["A"], value="new", description="Other")])
def test_same_id_and_value_on_another_target_do_not_confirm_a_scoped_write(rig, after):
    rig.state.page = cards(["A"])
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(rig.state, "page", after)
    result = rig.phone.set_text("new", selector=QUERY, timeout=.1, expect={"package": "demo"})
    assert result["executed"] is True and result["success"] is None
    assert not result["text_verification"]["matched"] and result["error"]["code"] == "TEXT_NOT_VERIFIED"


def test_scoped_unicode_get_text_requires_the_same_scope_as_the_write(rig):
    rig.state.page = cards(["A", "B"])
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(rig.state, "page", cards(["B", "A"], value=".."))
    rig.device.editor_text.return_value = "🧪"
    result = rig.phone.set_text("🧪", selector=QUERY)
    assert result["success"] and result["text_verification"]["source"] == "uiautomator2.get_text"
    assert rig.device.editor_text.call_args.kwargs["scope"] == rig.device.set_text.call_args.kwargs["scope"]


def test_broad_container_does_not_confirm_from_another_branch_of_the_same_list(rig):
    def layout(after_write):
        first = '<node resource-id="row" package="demo"><node class="Title" text="A" package="demo"/>'
        editor = ('<node class="android.widget.EditText" resource-id="edit" bounds="[0,30][98,60]" '
                  f'package="demo" text="{"new" if after_write else ""}"/>')
        second = '<node resource-id="row" package="demo"><node class="Title" text="B" package="demo"/>'
        xml = ('<hierarchy><node resource-id="list" package="demo">' + first + ("" if after_write else editor)
               + '</node>' + second + (editor if after_write else "") + '</node></node></hierarchy>')
        return Page(page().display, parse_hierarchy(xml, (100, 200)), xml)

    query = {"resource_id": "edit", "within": {"resource_id": "list", "contains_text": "A"}}
    after = layout(True)
    assert len(after.native_matches(Selector(**query))) == 1  # B's field is inside the same list.
    rig.state.page = layout(False)
    rig.device.set_text.side_effect = lambda *args, **kwargs: setattr(rig.state, "page", after)
    result = rig.phone.set_text("new", selector=query, timeout=.1)
    assert result["error"]["code"] == "TEXT_NOT_VERIFIED" and result["executed"] is True


def test_selector_with_an_indistinguishable_editable_title_fails_closed(rig):
    tree = cards(["A"])
    xml = tree.xml.replace('class="android.widget.TextView"', 'class="android.widget.EditText"')
    rig.state.page = Page(tree.display, parse_hierarchy(xml, tree.display.size), xml)
    result = rig.phone.set_text("new", selector=QUERY)
    assert result["error"]["code"] == "EDITOR_SCOPE_UNSUPPORTED" and result["executed"] is False
    rig.device.set_text.assert_not_called()


@pytest.mark.parametrize("other_fills_original_position", [False, True])
def test_scoped_editor_action_distinguishes_rebound_field_and_departed_field(rig, other_fills_original_position):
    start = cards(["A"])
    xml = start.xml.replace('enabled="true"', 'enabled="true" focused="true"')
    rig.state.page = Page(start.display, parse_hierarchy(xml, start.display.size), xml)
    after = cards(["B"]) if other_fills_original_position else page()
    after.elements.append(native("Handled"))
    binding = Mock()
    binding.commit.side_effect = lambda **_: setattr(rig.state, "page", after)
    rig.device.bound_editor.side_effect = lambda editor: nullcontext(binding)
    result = rig.phone.editor_action("search",selector=QUERY,timeout=.1,expect={"element":{"text":"Handled"}})
    assert result["executed"] is True and result["postcondition"]["element"]["text"] == "Handled"
    if other_fills_original_position:
        assert result["status"] == "unverified" and result["error"]["code"] == "EDITOR_IDENTITY_UNCONFIRMED"
    else:
        assert result["success"] is True
